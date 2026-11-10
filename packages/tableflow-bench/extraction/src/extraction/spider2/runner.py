"""Resumable, public-resource-only SQL generation for Spider 2.0-Lite."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable, Protocol, Sequence
from urllib.parse import urlsplit

from tableflow.extraction.agents.interactive_sql_agent import (
    InteractiveExtractionTurn,
    InteractiveSQLAgent,
)

from .models import SpiderTask
from .resources import build_compact_context, materialize_public_workspace
from .sampling import dataset_sha256, load_tasks


_SQL_FENCE = re.compile(r"```(?:sql)?\s*(.*?)```", re.IGNORECASE | re.DOTALL)
_SQL_MARKER = re.compile(r"SQL_FINAL\s*:\s*(.*)", re.IGNORECASE | re.DOTALL)
_INFRA_MARKERS = ("429", "502", "503", "504", "timeout", "connection", "rate limit")


@dataclass
class SpiderRunRecord:
    """One agent-generated SQL submission; official scoring remains separate."""

    backend: str
    model: str
    run_id: str
    task_id: str
    database: str
    dialect: str
    elapsed_seconds: float
    input_tokens: int = 0
    output_tokens: int = 0
    cached_input_tokens: int = 0
    sql_path: str | None = None
    error_class: str | None = None
    error: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class SpiderSQLGenerator(Protocol):
    backend_name: str
    runtime_metadata: dict[str, Any]

    def generate(self, task: SpiderTask, *, spider_root: str | Path) -> tuple[str, dict[str, int]]:
        """Return one SQL statement and provider-reported usage."""


def _safe_host(url: str | None) -> str:
    return urlsplit(str(url or "")).netloc


def _platform_command(command: Sequence[str]) -> list[str]:
    executable = str(command[0])
    extension = os.path.splitext(executable)[1].lower()
    if os.name == "nt" and extension in {".cmd", ".bat"}:
        return [
            os.environ.get("COMSPEC", "cmd.exe"),
            "/d",
            "/s",
            "/c",
            subprocess.list2cmdline(list(command)),
        ]
    return list(command)


def _sql_from_text(value: str) -> str:
    raw = str(value or "").strip()
    matches = _SQL_FENCE.findall(raw)
    if matches:
        raw = matches[-1].strip()
    else:
        marker = _SQL_MARKER.search(raw)
        if marker:
            raw = marker.group(1).strip()
    raw = raw.strip().strip("`").strip()
    if not raw or not re.match(r"^(?:with|select|insert|update|delete|merge|create|alter|drop)\b", raw, re.I):
        raise ValueError("Agent output did not contain one executable SQL statement.")
    return raw


def _json_rows(stdout: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    raw = str(stdout or "").strip()
    try:
        payload = json.loads(raw)
        if isinstance(payload, dict):
            rows.append(payload)
    except json.JSONDecodeError:
        for line in raw.splitlines():
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(payload, dict):
                rows.append(payload)
    return rows


def _usage_rows(row: dict[str, Any]) -> list[dict[str, Any]]:
    direct = row.get("usage")
    if isinstance(direct, dict):
        return [direct]
    model_usage = row.get("modelUsage")
    if isinstance(model_usage, dict):
        return [value for value in model_usage.values() if isinstance(value, dict)]
    return []


def _parse_cli_sql(stdout: str, *, input_includes_cached: bool) -> tuple[str, dict[str, int], str]:
    rows = _json_rows(stdout)
    if not rows:
        raise ValueError("Headless CLI produced no machine-readable JSON output.")
    usage = {"input_tokens": 0, "output_tokens": 0, "cached_input_tokens": 0}
    model = ""
    texts: list[str] = []
    for row in rows:
        model = str(row.get("model") or model)
        if not model and isinstance(row.get("modelUsage"), dict) and len(row["modelUsage"]) == 1:
            model = str(next(iter(row["modelUsage"])))
        for usage_row in _usage_rows(row):
            usage["input_tokens"] += int(usage_row.get("input_tokens") or usage_row.get("prompt_tokens") or 0)
            usage["output_tokens"] += int(usage_row.get("output_tokens") or usage_row.get("completion_tokens") or 0)
            usage["cached_input_tokens"] += int(
                usage_row.get("cached_input_tokens") or usage_row.get("cache_read_input_tokens") or 0
            )
        item = row.get("item") if isinstance(row.get("item"), dict) else {}
        message = row.get("message") if isinstance(row.get("message"), dict) else {}
        # Claude emits a final ``result`` in its JSON format. Codex emits a
        # JSONL ``item.completed`` event whose agent-message text lives on the
        # nested item.  Accept only final/agent-message payloads so SQL in a
        # tool trace cannot be mistaken for the model's submission.
        item_type = str(item.get("type") or "").lower()
        event_type = str(row.get("type") or "").lower()
        item_text = item.get("text") if item_type in {"agent_message", "message", "final"} else None
        message_text = message.get("content") if event_type in {"message", "assistant_message"} else None
        for candidate in (
            row.get("result"),
            row.get("text"),
            item_text,
            message_text,
        ):
            if isinstance(candidate, str):
                texts.append(candidate)
    if input_includes_cached:
        usage["input_tokens"] = max(usage["input_tokens"] - usage["cached_input_tokens"], 0)
    for candidate in reversed(texts):
        try:
            return _sql_from_text(candidate), usage, model
        except ValueError:
            continue
    # Keep a bounded local protocol excerpt in the run record.  This makes a
    # CLI shape change diagnosable without putting full task workspaces or any
    # credentials in source control; result directories are gitignored.
    excerpt = str(stdout or "").strip()[-4000:]
    raise ValueError(
        "Headless CLI JSON did not contain an executable SQL result. "
        f"Protocol excerpt: {excerpt}"
    )


@dataclass
class OurSQLGenerator:
    """Run the product's Direct/quality-gate path against public Spider context."""

    model: str
    api_base: str
    api_key: str
    backend_name: str = "our"
    runtime_metadata: dict[str, Any] = field(init=False)

    def __post_init__(self) -> None:
        self._agent = InteractiveSQLAgent(
            model=self.model,
            api_base=self.api_base,
            api_key=self.api_key,
        )
        self.runtime_metadata = {
            "adapter": type(self).__name__,
            "pipeline": "product_direct_quality_gate",
            "api_base_host": _safe_host(self.api_base),
            "usage_source": "provider_response",
            "context_source": "deterministic_public_schema_retrieval",
        }

    def generate(self, task: SpiderTask, *, spider_root: str | Path) -> tuple[str, dict[str, int]]:
        context = build_compact_context(task, spider_root=spider_root)
        turn = InteractiveExtractionTurn(
            task_id=task.instance_id,
            mode="spider2-lite",
            phase=1,
            objective=task.question,
            feedback="Generate the final SQL from the supplied public context.",
            allowed_actions=("submit_sql",),
            action_descriptions={"submit_sql": f"Submit final {task.dialect} SQL."},
            initial_context={"public_schema_and_knowledge": context, "sql_dialect": task.dialect},
            submission_remaining=1,
        )
        decision = self._agent.next_action(turn)
        if decision.model != self.model:
            raise RuntimeError(f"Resolved model {decision.model!r} does not match {self.model!r}.")
        sql = _sql_from_text(str(decision.arguments.get("sql") or decision.arguments.get("text") or ""))
        self.runtime_metadata["resolved_model"] = decision.model
        return sql, decision.usage


@dataclass
class HeadlessSQLGenerator:
    """Let Claude Code or Codex use all task-scoped public files read-only."""

    backend_name: str
    executable: str
    model: str
    command_args: Sequence[str]
    api_base: str | None
    api_key: str | None
    input_includes_cached: bool = False
    timeout_seconds: float = 600.0
    runtime_metadata: dict[str, Any] = field(init=False)

    def __post_init__(self) -> None:
        resolved = shutil.which(self.executable)
        if not resolved:
            raise RuntimeError(f"Required headless CLI {self.executable!r} is not on PATH.")
        self.executable = resolved
        self.runtime_metadata = {
            "adapter": type(self).__name__,
            "cli": self.executable,
            "model": self.model,
            "api_base_host": _safe_host(self.api_base),
            "usage_source": "cli_machine_output",
            "context_source": "task_scoped_public_workspace",
        }

    def generate(self, task: SpiderTask, *, spider_root: str | Path) -> tuple[str, dict[str, int]]:
        with tempfile.TemporaryDirectory(prefix="tableflow-spider2-") as directory:
            workspace = materialize_public_workspace(
                task, spider_root=spider_root, workspace=Path(directory) / "public_task"
            )
            prompt = (
                "Solve the Spider 2.0-Lite task in TASK.md. You may inspect all files in this "
                "task-scoped public workspace, including schema, task knowledge, and dialect "
                "documentation. Do not read or use paths outside this workspace. Return exactly "
                "one executable SQL statement in a fenced ```sql block, with no explanation."
            )
            replacements = {"{model}": self.model, "{api_base}": str(self.api_base or "").rstrip("/")}
            command = [
                part.replace("{model}", replacements["{model}"]).replace("{api_base}", replacements["{api_base}"])
                for part in [self.executable, *self.command_args]
            ]
            environment = os.environ.copy()
            if self.api_key:
                environment["OPENAI_API_KEY"] = self.api_key
                environment["ANTHROPIC_API_KEY"] = self.api_key
            if self.api_base:
                environment["OPENAI_BASE_URL"] = self.api_base
                environment["OPENAI_API_BASE"] = self.api_base
                environment["ANTHROPIC_BASE_URL"] = self.api_base.removesuffix("/v1")
            completed = subprocess.run(
                _platform_command(command),
                input=prompt,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=environment,
                cwd=workspace,
                timeout=self.timeout_seconds,
                check=False,
            )
            if completed.returncode:
                detail = ((completed.stderr or "") + "\n" + (completed.stdout or ""))[-8000:]
                raise RuntimeError(f"{self.backend_name} headless command failed: {detail}")
            sql, usage, resolved_model = _parse_cli_sql(
                str(completed.stdout or ""), input_includes_cached=self.input_includes_cached
            )
        if resolved_model and resolved_model != self.model:
            raise RuntimeError(f"Resolved model {resolved_model!r} does not match {self.model!r}.")
        self.runtime_metadata["resolved_model"] = resolved_model or self.model
        self.runtime_metadata["resolved_model_source"] = "cli_output" if resolved_model else "cli_argument"
        return sql, usage


def claude_code_generator(*, model: str, api_base: str, api_key: str) -> HeadlessSQLGenerator:
    return HeadlessSQLGenerator(
        backend_name="claude-code",
        executable=os.getenv("SPIDER2_CLAUDE_EXECUTABLE", "claude"),
        model=model,
        api_base=api_base,
        api_key=api_key,
        command_args=(
            "-p", "--output-format", "json", "--model", "{model}",
            # The temporary workspace contains only the task's public files.
            # Claude Code's ``dontAsk`` mode rejects even explicitly listed
            # read tools, so use non-interactive permission bypass together
            # with the read-only tool allow-list and task-scoped working dir.
            "--permission-mode", "bypassPermissions", "--tools", "Read,Glob,Grep",
        ),
    )


def codex_generator(*, model: str, api_base: str, api_key: str) -> HeadlessSQLGenerator:
    return HeadlessSQLGenerator(
        backend_name="codex",
        executable=os.getenv("SPIDER2_CODEX_EXECUTABLE", "codex"),
        model=model,
        api_base=os.getenv("SPIDER2_CODEX_API_BASE") or api_base,
        api_key=api_key,
        input_includes_cached=True,
        command_args=(
            "exec", "--json", "--model", "{model}",
            "-c", "model_provider=tableflow_gateway",
            "-c", "model_providers.tableflow_gateway.name=TableFlowGateway",
            "-c", "model_providers.tableflow_gateway.base_url={api_base}",
            "-c", "model_providers.tableflow_gateway.env_key=OPENAI_API_KEY",
            "-c", "model_providers.tableflow_gateway.wire_api=responses",
            "-c", "model_providers.tableflow_gateway.requires_openai_auth=false",
            "--sandbox", "read-only", "--skip-git-repo-check", "--ephemeral",
            "--ignore-user-config", "--ignore-rules",
        ),
    )


def load_completed_records(output_path: str | Path) -> dict[tuple[str, str, str, str], SpiderRunRecord]:
    path = Path(output_path)
    completed: dict[tuple[str, str, str, str], SpiderRunRecord] = {}
    if not path.is_file():
        return completed
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = SpiderRunRecord(**json.loads(line))
        key = (row.backend, row.model, row.run_id, row.task_id)
        if row.error_class != "infra_failure":
            completed[key] = row
    return completed


def load_manifest_task_ids(
    manifest_path: str | Path, *, data_path: str | Path
) -> list[str]:
    """Validate the committed, data-free manifest before a model call."""

    path = Path(manifest_path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    task_ids = payload.get("task_ids")
    if not isinstance(task_ids, list) or not task_ids or not all(isinstance(item, str) for item in task_ids):
        raise ValueError(f"Spider manifest {path} has no valid task_ids list.")
    expected_hash = str(payload.get("dataset_sha256") or "")
    actual_hash = dataset_sha256(data_path)
    if expected_hash != actual_hash:
        raise ValueError(
            f"Spider manifest dataset SHA-256 does not match public data: {expected_hash} != {actual_hash}."
        )
    if len(set(task_ids)) != len(task_ids):
        raise ValueError("Spider manifest contains duplicate task IDs.")
    return list(task_ids)


def _append_record(path: Path, record: SpiderRunRecord) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record.to_dict(), ensure_ascii=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def _error_class(exc: Exception) -> str:
    detail = str(exc).lower()
    return "infra_failure" if any(marker in detail for marker in _INFRA_MARKERS) else "agent_failure"


def run_tasks(
    *,
    data_path: str | Path,
    spider_root: str | Path,
    task_ids: Iterable[str],
    generator: SpiderSQLGenerator,
    output_path: str | Path,
    sql_directory: str | Path,
    run_id: str,
    resume: bool = False,
) -> list[SpiderRunRecord]:
    """Generate one SQL file per task, persisting each result before the next."""

    tasks = {task.instance_id: task for task in load_tasks(data_path)}
    output = Path(output_path)
    sql_root = Path(sql_directory)
    completed = load_completed_records(output) if resume else {}
    records: list[SpiderRunRecord] = []
    for task_id in task_ids:
        task = tasks.get(str(task_id))
        if task is None:
            raise ValueError(f"Task {task_id!r} is not present in public Spider data.")
        key = (generator.backend_name, generator.model, run_id, task.instance_id)
        if key in completed:
            records.append(completed[key])
            continue
        started = time.perf_counter()
        try:
            sql, usage = generator.generate(task, spider_root=spider_root)
            sql_path = sql_root / f"{task.instance_id}.sql"
            sql_path.parent.mkdir(parents=True, exist_ok=True)
            sql_path.write_text(sql.rstrip() + "\n", encoding="utf-8")
            record = SpiderRunRecord(
                backend=generator.backend_name,
                model=generator.model,
                run_id=run_id,
                task_id=task.instance_id,
                database=task.database,
                dialect=task.dialect,
                elapsed_seconds=time.perf_counter() - started,
                input_tokens=int(usage.get("input_tokens") or 0),
                output_tokens=int(usage.get("output_tokens") or 0),
                cached_input_tokens=int(usage.get("cached_input_tokens") or 0),
                sql_path=str(sql_path),
                metadata=dict(generator.runtime_metadata),
            )
        except Exception as exc:
            record = SpiderRunRecord(
                backend=generator.backend_name,
                model=generator.model,
                run_id=run_id,
                task_id=task.instance_id,
                database=task.database,
                dialect=task.dialect,
                elapsed_seconds=time.perf_counter() - started,
                error_class=_error_class(exc),
                error=str(exc)[-8000:],
                metadata=dict(generator.runtime_metadata),
            )
        _append_record(output, record)
        records.append(record)
    return records
