"""Resumable, task-isolated Spider 2.0 DBT agent evaluation."""

from __future__ import annotations

import json
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Mapping, Protocol, Sequence
from urllib.parse import urlsplit

import requests
import duckdb

from .models import Spider2DbtTask
from .preflight import load_tasks
from .resources import materialize_public_workspace


_FINAL_MARKER = re.compile(r"DBT_FINAL\s*:\s*([^\s`]+)", re.IGNORECASE)
_ALLOWED_DBT_COMMANDS = {"build", "clean", "compile", "debug", "deps", "ls", "parse", "run", "test"}
_RUNTIME_DIRECTORIES = {"target", "dbt_packages", "logs", ".git", "__pycache__"}
_RUNTIME_FILES = {".user.yml"}
_MATERIALIZABLE_SUFFIXES = {".sql", ".yml", ".yaml", ".csv", ".py", ".parquet"}


def _is_infrastructure_failure(message: str) -> bool:
    normalized = message.casefold()
    # A headless CLI consuming the task-wide deadline is a bounded agent
    # outcome, not a transient provider outage. Retrying it automatically
    # would repeat the same long trace and distort both cost and metrics.
    # subprocess.TimeoutExpired renders commands as ``Command '['binary', …]``;
    # accept both quoted and unquoted forms so an agent exhausting its task
    # budget is not reported as a transient infrastructure outage.
    if "timed out after" in normalized and (
        "command [" in normalized or "command '[" in normalized
    ):
        return False
    return any(
        token in normalized
        for token in (
            "429", "502", "503", "504", "524", "timeout", "connection",
            "401", "403", "404", "unauthorized", "forbidden",
            "model unavailable", "model is not available", "no available channel",
            "provider temporarily unavailable", "temporary server issue",
            "upstream_error", "upstream service temporarily unavailable",
            "上游服务暂时不可用",
        )
    )


@dataclass
class DbtRunRecord:
    backend: str
    model: str
    run_id: str
    task_id: str
    elapsed_seconds: float
    input_tokens: int = 0
    output_tokens: int = 0
    cached_input_tokens: int = 0
    answer_or_path: str = ""
    answer_type: str = "answer"
    changed_files: list[str] = field(default_factory=list)
    error_class: str | None = None
    error: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class DbtProjectGenerator(Protocol):
    backend_name: str
    model: str
    runtime_metadata: dict[str, Any]

    def run(self, task: Spider2DbtTask, *, workspace: Path) -> tuple[str, dict[str, int], list[dict[str, Any]]]:
        """Edit one isolated workspace and return a relative deliverable path."""


def _safe_host(value: str | None) -> str:
    return urlsplit(str(value or "")).netloc


def _safe_relative(workspace: Path, value: str) -> Path:
    candidate = Path(str(value or "").strip().replace("\\", "/"))
    if not candidate.parts or candidate.is_absolute() or ".." in candidate.parts:
        raise ValueError("Path must be a non-empty relative workspace path.")
    resolved = (workspace / candidate).resolve()
    if resolved != workspace and workspace not in resolved.parents:
        raise ValueError("Path escapes the task workspace.")
    return resolved


def _inventory(workspace: Path) -> str:
    entries: list[str] = []
    for path in sorted(workspace.rglob("*")):
        if path.is_file() and path.suffix.lower() != ".duckdb":
            entries.append(str(path.relative_to(workspace)).replace("\\", "/"))
    return "\n".join(entries[:240])


def _snapshot(workspace: Path, *, include_databases: bool = True) -> dict[str, bytes]:
    snapshot: dict[str, bytes] = {}
    for path in workspace.rglob("*"):
        relative = path.relative_to(workspace)
        if (
            not path.is_file()
            or path.suffix.lower() == ".log"
            or relative.as_posix() in _RUNTIME_FILES
            or any(part in _RUNTIME_DIRECTORIES for part in relative.parts)
        ):
            continue
        if path.suffix.lower() == ".duckdb":
            if not include_databases:
                continue
            with path.open("rb") as handle:
                content = b"sha256:" + hashlib.file_digest(handle, "sha256").digest()
        else:
            content = path.read_bytes()
        snapshot[str(relative).replace("\\", "/")] = content
    return snapshot


def _changed_files(before: dict[str, bytes], workspace: Path) -> list[str]:
    after = _snapshot(workspace)
    return sorted(path for path, content in after.items() if before.get(path) != content)


def _materialization_revision(snapshot: Mapping[str, bytes]) -> dict[str, Any]:
    return {
        "kind": "dbt_source_revision_v1",
        "inputs": {name: hashlib.sha256(content).hexdigest()
                   for name, content in snapshot.items()
                   if Path(name).suffix.lower() in _MATERIALIZABLE_SUFFIXES},
        "databases": {name: content.hex() for name, content in snapshot.items()
                      if name.lower().endswith(".duckdb")},
    }


def _valid_materialization_checkpoint(checkpoint: Any) -> bool:
    return (isinstance(checkpoint, Mapping) and checkpoint.get("kind") == "dbt_source_revision_v1"
            and isinstance(checkpoint.get("inputs"), Mapping) and isinstance(checkpoint.get("databases"), Mapping))


def _recorded_materialization_is_stale(
    checkpoint: Any, revision: Mapping[str, Any], attempt: Mapping[str, Any] | None = None,
) -> bool:
    if not _valid_materialization_checkpoint(checkpoint):
        return isinstance(attempt, Mapping) and attempt.get('command') in {'run', 'build'}
    return (checkpoint.get("coverage") != "full_project"
                 or checkpoint.get("inputs") != revision["inputs"]
                 or checkpoint.get("databases") != revision["databases"]
                 or (attempt is not None and checkpoint.get("invocation") != attempt))


def _refresh_dbt_options(options: Sequence[str]) -> list[str]:
    """Replace selection only; retain the agent's vars/target and other options."""
    filters = {"--select", "-s", "--models", "--model", "-m", "--exclude", "--selector"}
    result, index = [], 0
    while index < len(options):
        option = options[index]
        index += 1
        if not option.startswith("--") and option[:2] in {"-s", "-m"} and len(option) > 2:
            continue
        if option.split("=", 1)[0] in filters:
            if "=" not in option:
                while index < len(options) and not options[index].startswith("-"):
                    index += 1
        else:
            result.append(option)
    return result


def _usage_from_json_output(stdout: str) -> dict[str, int]:
    usage = {"input_tokens": 0, "output_tokens": 0, "cached_input_tokens": 0}
    for raw in str(stdout or "").splitlines():
        try:
            row = json.loads(raw)
        except json.JSONDecodeError:
            continue
        candidates = [row.get("usage")]
        if isinstance(row.get("modelUsage"), dict):
            candidates.extend(row["modelUsage"].values())
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            usage["input_tokens"] += int(candidate.get("input_tokens") or candidate.get("prompt_tokens") or 0)
            usage["output_tokens"] += int(candidate.get("output_tokens") or candidate.get("completion_tokens") or 0)
            usage["cached_input_tokens"] += int(candidate.get("cached_input_tokens") or candidate.get("cache_read_input_tokens") or 0)
    return usage


def _text_from_json_output(stdout: str) -> str:
    texts: list[str] = []
    for raw in str(stdout or "").splitlines():
        try:
            row = json.loads(raw)
        except json.JSONDecodeError:
            continue
        item = row.get("item") if isinstance(row.get("item"), dict) else {}
        message = row.get("message") if isinstance(row.get("message"), dict) else {}
        for value in (row.get("result"), row.get("text"), item.get("text"), message.get("content")):
            if isinstance(value, str):
                texts.append(value)
    return "\n".join(texts)


def _cli_reported_provider_fault(text: str) -> bool:
    """Recognize gateway diagnostics that some headless CLIs return as text.

    A zero-exit CLI process is not a valid project delivery when its only
    result is a provider outage notice.  Without this check the unchanged
    source DuckDB file could be submitted and falsely counted as a candidate.
    """

    normalized = str(text or "").casefold()
    return any(
        marker in normalized
        for marker in (
            "ai provider temporarily unavailable",
            "provider temporarily unavailable",
            "temporary server issue",
            "gateway temporarily unavailable",
        )
    )


def _platform_command(command: Sequence[str]) -> list[str]:
    if os.name == "nt" and Path(command[0]).suffix.lower() in {".cmd", ".bat"}:
        return [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/s", "/c", subprocess.list2cmdline(list(command))]
    return list(command)


@dataclass
class HeadlessDbtGenerator:
    """Native Claude Code/Codex adapter with the full task workspace available."""

    backend_name: str
    executable: str
    model: str
    command_args: Sequence[str]
    api_base: str
    api_key: str
    dbt_executable: str = "dbt"
    timeout_seconds: float = 1800.0
    max_turns: int = 20
    runtime_metadata: dict[str, Any] = field(init=False)

    def __post_init__(self) -> None:
        resolved = shutil.which(self.executable)
        if not resolved:
            raise RuntimeError(f"Required headless CLI {self.executable!r} is not on PATH.")
        self.executable = resolved
        self.runtime_metadata = {
            "adapter": type(self).__name__,
            "model": self.model,
            "cli": self.executable,
            "api_base_host": _safe_host(self.api_base),
            "workspace_policy": "isolated_writable_public_project",
            "usage_source": "cli_machine_output",
            "step_budget_policy": "bridge_enforced_model_requests",
            "process_timeout_policy": "infrastructure_watchdog_only",
            "dbt_executable": self.dbt_executable,
        }

    def run(self, task: Spider2DbtTask, *, workspace: Path) -> tuple[str, dict[str, int], list[dict[str, Any]]]:
        discovery_limit = max(4, self.max_turns // 4)
        final_window = max(4, self.max_turns // 4)
        validation_start = max(discovery_limit + 1, self.max_turns - final_window + 1)
        prompt = (
            "Solve the DBT task in TASK.md. You have an isolated writable project directory. "
            "Start with TASK.md and only the directly relevant project files; do not use web search or broad recursive "
            "directory listings unless a targeted inspection is insufficient. Do not inspect dbt_packages or dependency "
            "sources unless TASK.md explicitly requires them. Make the required SQL edit early, then run "
            "dbt commands to validate the changed project before finishing. "
            f"Do not access files outside this workspace. Your mandatory command budget is {self.max_turns}; count every command before running it. "
            f"Complete necessary inspection by command {discovery_limit}, "
            "then create or edit the required SQL deliverable; "
            "use one targeted command to inspect multiple directly relevant files when possible. "
            f"From command {validation_start} onward, do not begin new exploration: only run dbt, repair the existing "
            "deliverable, and submit it. Reserve the final response for submission, even if validation is incomplete. "
            "If a command fails, make one focused repair; do not repeat an unchanged command. When finished, reply exactly with "
            "`DBT_FINAL: <relative path to the primary changed deliverable file>` and no other text."
        )
        command = [
            part.replace("{model}", self.model).replace("{api_base}", self.api_base.rstrip("/"))
            for part in [self.executable, *self.command_args]
        ]
        if self.backend_name == "codex":
            # Codex must be told explicitly that this temporary project is its
            # writable workspace. Otherwise it can conservatively return only
            # editing advice despite the subprocess having the correct cwd.
            command.extend(["-C", str(workspace)])
        env = os.environ.copy()
        bridge_session = f"tf-eval-v1-{self.max_turns}-{uuid.uuid4().hex}"
        bridge_host = (urlsplit(self.api_base).hostname or "").casefold()
        uses_local_bridge = bridge_host in {"127.0.0.1", "localhost", "::1"}
        cli_key = bridge_session if uses_local_bridge else self.api_key
        env["OPENAI_API_KEY"] = cli_key
        env["ANTHROPIC_API_KEY"] = cli_key
        env["OPENAI_BASE_URL"] = self.api_base
        env["OPENAI_API_BASE"] = self.api_base
        env["ANTHROPIC_BASE_URL"] = self.api_base.removesuffix("/v1")
        process = subprocess.Popen(
            _platform_command(command), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", cwd=workspace, env=env,
            # The Windows .cmd shims launch a CLI child. A normal
            # subprocess.run timeout only kills the shim, leaving that child
            # alive after the bridge-enforced step budget has ended.
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
        )
        try:
            stdout, stderr = process.communicate(prompt, timeout=self.timeout_seconds)
        except subprocess.TimeoutExpired as exc:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                    capture_output=True, text=True, timeout=20, check=False,
                )
            else:
                process.kill()
            stdout, stderr = process.communicate()
            self.runtime_metadata["last_usage"] = _usage_from_json_output(stdout)
            raise RuntimeError(
                f"{self.backend_name} CLI infrastructure watchdog expired after {self.timeout_seconds:.0f} seconds."
            ) from exc
        completed = subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
        if completed.returncode:
            detail = ((completed.stderr or "") + "\n" + (completed.stdout or ""))[-6000:]
            raise RuntimeError(f"{self.backend_name} CLI failed: {detail}")
        text = _text_from_json_output(completed.stdout)
        if uses_local_bridge:
            try:
                status = requests.get(
                    self.api_base.rstrip("/") + "/tableflow/budget",
                    headers={
                        "Authorization": f"Bearer {bridge_session}",
                        "x-api-key": bridge_session,
                    },
                    timeout=5,
                )
                if status.ok:
                    self.runtime_metadata["model_step_budget"] = status.json()
            except requests.RequestException:
                self.runtime_metadata["model_step_budget"] = {"enabled": True, "status": "unavailable"}
        if _cli_reported_provider_fault(text):
            raise RuntimeError(
                f"{self.backend_name} CLI reported provider temporarily unavailable: {text[-1000:]}"
            )
        match = _FINAL_MARKER.search(text)
        answer = match.group(1) if match else ""
        return answer, _usage_from_json_output(completed.stdout), [{"action": "native_cli", "response": text[-4000:]}]


@dataclass
class OurDbtGenerator:
    """Run the product's bounded project-action bridge against a DBT workspace."""

    model: str
    api_base: str
    api_key: str
    dbt_executable: str
    max_turns: int = 16
    # None leaves provider generation length at its native default. This is
    # needed when a shared action budget, rather than an Our-only token cap,
    # defines the evaluation contract.
    max_action_tokens: int | None = 2400
    provider_json_mode: bool = True
    completion_grace_turns: int = 4
    request_timeout_seconds: float = 180.0
    task_timeout_seconds: float | None = None
    transport_retries: int = 2
    agent_mode: str = "project_actions"
    backend_name: str = "our"
    delivery_contract: dict | None = None
    runtime_metadata: dict[str, Any] = field(init=False)

    def __post_init__(self) -> None:
        if self.delivery_contract is not None and not isinstance(self.delivery_contract, dict):
            raise ValueError("delivery_contract must be an explicit dictionary")
        self.runtime_metadata = {
            "adapter": type(self).__name__,
            "pipeline": "bounded_project_action_bridge",
            "agent_mode": self.agent_mode,
            "api_base_host": _safe_host(self.api_base),
            "workspace_policy": "isolated_writable_public_project",
            "usage_source": "provider_response",
            "completion_grace_turns": self.completion_grace_turns,
            "max_action_tokens": self.max_action_tokens,
            "provider_json_mode": self.provider_json_mode,
            "request_timeout_seconds": self.request_timeout_seconds,
            "task_timeout_seconds": self.task_timeout_seconds,
            "transport_retries": self.transport_retries,
        }
        if self.agent_mode not in {"legacy_json", "project_actions", "native_tools"}:
            raise ValueError("agent_mode must be legacy_json, project_actions, or native_tools.")
        if self.max_action_tokens is not None and self.max_action_tokens <= 0:
            raise ValueError("max_action_tokens must be positive when specified.")
        if self.request_timeout_seconds <= 0 or (self.task_timeout_seconds is not None and self.task_timeout_seconds <= 0) or self.transport_retries < 0:
            raise ValueError("request_timeout_seconds must be positive, optional task_timeout_seconds must be positive, and transport_retries non-negative.")

    @staticmethod
    def _read(workspace: Path, arguments: dict[str, Any]) -> dict[str, Any]:
        path = _safe_relative(workspace, str(arguments.get("path") or ""))
        if not path.is_file() or path.suffix.lower() == ".duckdb":
            raise ValueError("read_file requires an existing non-database file.")
        return {"success": True, "content": path.read_text(encoding="utf-8", errors="replace")[:16000]}

    @staticmethod
    def _write(workspace: Path, arguments: dict[str, Any]) -> dict[str, Any]:
        path = _safe_relative(workspace, str(arguments.get("path") or ""))
        if path.suffix.lower() not in {".sql", ".yml", ".yaml", ".md", ".csv"}:
            raise ValueError("write_file permits dbt source, configuration, documentation, and seed files only.")
        content = arguments.get("content")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("write_file requires non-empty text content.")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return {"success": True, "path": str(path.relative_to(workspace)).replace("\\", "/")}

    def _run_dbt(self, workspace: Path, arguments: dict[str, Any]) -> dict[str, Any]:
        command = str(arguments.get("command") or "").strip().lower()
        if command not in _ALLOWED_DBT_COMMANDS:
            raise ValueError(f"run_dbt command must be one of: {', '.join(sorted(_ALLOWED_DBT_COMMANDS))}")
        options = arguments.get("options") or []
        if not isinstance(options, list) or not all(isinstance(option, str) for option in options):
            raise ValueError("run_dbt options must be a JSON array of strings.")
        if any(option in {"--project-dir", "--profiles-dir"} or Path(option).is_absolute() for option in options):
            raise ValueError("run_dbt options may not override the isolated project or profiles directory.")
        dbt_environment = os.environ.copy()
        dbt_environment.update({"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"})
        materializing = command in {"run", "build"}
        if materializing:
            inputs_before = _materialization_revision(_snapshot(workspace, include_databases=False))["inputs"]
            self.runtime_metadata["last_dbt_materialization_attempt"] = {"command": command, "options": list(options)}
        completed = subprocess.run(
            [self.dbt_executable, command, *options, "--project-dir", str(workspace), "--profiles-dir", str(workspace)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", cwd=workspace,
            timeout=180, check=False, env=dbt_environment,
        )
        output = ((completed.stdout or "") + "\n" + (completed.stderr or ""))[-6000:]
        did_work = "nothing to do" not in output.casefold()
        if materializing and completed.returncode == 0 and did_work:
            revision = _materialization_revision(_snapshot(workspace))
            if revision["inputs"] == inputs_before:
                # Keep hashes out of tool responses/model prompts. They only
                # prove that no later edit invalidated this exact local run.
                initial = self.runtime_metadata.get("initial_dbt_inputs")
                csv_changed = (any(name.lower().endswith('.csv') and initial.get(name) != inputs_before.get(name)
                                  for name in initial.keys() | inputs_before.keys())
                               if isinstance(initial, Mapping) else any(name.lower().endswith('.csv') for name in inputs_before))
                self.runtime_metadata["dbt_materialization_checkpoint"] = {
                    **revision, "coverage": "full_project" if not options and (command == 'build' or not csv_changed)
                                             else "unverified_options_or_seeds",
                    "dbt_options": list(options),
                    "invocation": {"command": command, "options": list(options)},
                }
        return {
            "success": completed.returncode == 0,
            "validation_success": completed.returncode == 0 and did_work,
            "returncode": completed.returncode,
            "output": output,
        }

    @staticmethod
    def _is_redundant_dbt_command(history: list[dict[str, Any]], arguments: dict[str, Any]) -> bool:
        matching_steps = [
            int(event.get("step") or 0)
            for event in history
            if event.get("action") == "run_dbt" and event.get("arguments") == arguments
        ]
        if not matching_steps:
            return False
        last_matching_step = max(matching_steps)
        return not any(
            event.get("action") == "write_file"
            and bool((event.get("response") or {}).get("success"))
            and int(event.get("step") or 0) > last_matching_step
            for event in history
        )

    @staticmethod
    def _query_duckdb(workspace: Path, arguments: dict[str, Any]) -> dict[str, Any]:
        sql = str(arguments.get("sql") or "").strip()
        if not sql:
            raise ValueError("query_duckdb requires a non-empty SQL statement.")
        statement = sql.rstrip().rstrip(";").strip()
        if ";" in statement:
            raise ValueError("query_duckdb accepts exactly one SQL statement.")
        if not re.match(r"^(select|with|show|describe|desc|pragma|explain)\b", statement, re.IGNORECASE):
            raise ValueError("query_duckdb permits read-only exploration statements only.")
        requested = str(arguments.get("database") or "").strip()
        if requested:
            database = _safe_relative(workspace, requested)
            candidates = [database]
        else:
            candidates = sorted(workspace.glob("*.duckdb"))
        if len(candidates) != 1 or not candidates[0].is_file() or candidates[0].suffix.lower() != ".duckdb":
            raise ValueError("query_duckdb requires one existing project DuckDB file or an explicit relative database path.")
        limit = max(1, min(int(arguments.get("limit") or 20), 100))
        connection = duckdb.connect(str(candidates[0]), read_only=True)
        try:
            cursor = connection.execute(statement)
            columns = [str(item[0]) for item in (cursor.description or [])]
            rows = cursor.fetchmany(limit + 1)
        finally:
            connection.close()
        serialized = [[value if isinstance(value, (str, int, float, bool)) or value is None else str(value) for value in row] for row in rows[:limit]]
        return {
            "success": True,
            "database": str(candidates[0].relative_to(workspace)).replace("\\", "/"),
            "columns": columns,
            "rows": serialized,
            "truncated": len(rows) > limit,
        }

    @staticmethod
    def _list_files(workspace: Path, arguments: dict[str, Any]) -> dict[str, Any]:
        relative = str(arguments.get("path") or ".").strip()
        root = workspace if relative in {"", "."} else _safe_relative(workspace, relative)
        if not root.is_dir():
            raise ValueError("list_files requires a relative directory path.")
        limit = max(1, min(int(arguments.get("limit") or 80), 200))
        entries = [
            str(path.relative_to(workspace)).replace("\\", "/")
            for path in sorted(root.rglob("*"))
            if path.is_file()
            and path.suffix.lower() != ".duckdb"
            and not any(part in _RUNTIME_DIRECTORIES for part in path.relative_to(workspace).parts)
        ]
        return {"success": True, "files": entries[:limit], "truncated": len(entries) > limit}

    @staticmethod
    def _search_project(workspace: Path, arguments: dict[str, Any]) -> dict[str, Any]:
        query = str(arguments.get("query") or "").strip()
        if not query:
            raise ValueError("search_project requires a non-empty query.")
        relative = str(arguments.get("path") or ".").strip()
        root = workspace if relative in {"", "."} else _safe_relative(workspace, relative)
        if not root.is_dir():
            raise ValueError("search_project requires a relative directory path.")
        limit = max(1, min(int(arguments.get("limit") or 30), 80))
        matches: list[dict[str, Any]] = []
        for path in sorted(root.rglob("*")):
            relative_path = path.relative_to(workspace)
            if (
                not path.is_file()
                or path.suffix.lower() == ".duckdb"
                or any(part in _RUNTIME_DIRECTORIES for part in relative_path.parts)
            ):
                continue
            try:
                lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            for number, line in enumerate(lines, start=1):
                if query.casefold() in line.casefold():
                    matches.append(
                        {
                            "path": str(relative_path).replace("\\", "/"),
                            "line": number,
                            "content": line[:400],
                        }
                    )
                    if len(matches) >= limit:
                        return {"success": True, "matches": matches, "truncated": True}
        return {"success": True, "matches": matches, "truncated": False}

    @staticmethod
    def _native_tool_definitions() -> list[dict[str, Any]]:
        return [
            {
                "type": "function",
                "function": {
                    "name": "list_files",
                    "description": "List public project files below a relative directory. Database and runtime files are excluded.",
                    "parameters": {
                        "type": "object",
                        "properties": {"path": {"type": "string"}, "limit": {"type": "integer"}},
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "search_project",
                    "description": "Search public project text files for a term and return path, line number, and matching text.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "query": {"type": "string"},
                            "path": {"type": "string"},
                            "limit": {"type": "integer"},
                        },
                        "required": ["query"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "read_file",
                    "description": "Read one public relative project file.",
                    "parameters": {
                        "type": "object",
                        "properties": {"path": {"type": "string"}},
                        "required": ["path"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "write_file",
                    "description": "Create or replace a relative dbt model, configuration, documentation, or seed file.",
                    "parameters": {
                        "type": "object",
                        "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                        "required": ["path", "content"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "query_duckdb",
                    "description": "Run one read-only SQL statement against the task DuckDB to inspect schemas, source data, or generated models.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "sql": {"type": "string"},
                            "database": {"type": "string"},
                            "limit": {"type": "integer"},
                        },
                        "required": ["sql"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "run_dbt",
                    "description": "Run one dbt command in the isolated project and return its output.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "command": {"type": "string", "enum": sorted(_ALLOWED_DBT_COMMANDS)},
                            "options": {"type": "array", "items": {"type": "string"}},
                        },
                        "required": ["command"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "finish",
                    "description": "Finish only after validating the changed project with dbt. Provide the primary changed relative path.",
                    "parameters": {
                        "type": "object",
                        "properties": {"path": {"type": "string"}},
                        "required": ["path"],
                    },
                },
            },
        ]

    def _request_native_tools(self, messages: list[dict[str, Any]]) -> tuple[dict[str, Any], dict[str, int], dict[str, Any]]:
        try:
            response = requests.post(
                f"{self.api_base.rstrip('/')}/chat/completions",
                headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
                json={
                    "model": self.model,
                    "messages": messages,
                    "temperature": 0,
                    "max_tokens": 2400,
                    "tools": self._native_tool_definitions(),
                    "tool_choice": "auto",
                },
                timeout=180,
            )
        except requests.RequestException as exc:
            raise RuntimeError(f"DBT native-tool model connection failure: {exc}") from exc
        if response.status_code >= 400:
            raise RuntimeError(f"DBT native-tool model error {response.status_code}: {response.text[-1000:]}")
        payload = response.json()
        message = dict(((payload.get("choices") or [{}])[0].get("message") or {}))
        tool_calls = message.get("tool_calls")
        if not isinstance(tool_calls, list) or not tool_calls:
            content = str(message.get("content") or "")
            match = _FINAL_MARKER.search(content)
            if match:
                return {"action": "finish", "arguments": {"path": match.group(1)}}, self._usage(payload), message
            raise ValueError("DBT native-tool response did not contain a tool call or DBT_FINAL marker.")
        call = tool_calls[0]
        function = call.get("function") if isinstance(call, dict) else None
        action = str((function or {}).get("name") or "").strip()
        raw_arguments = str((function or {}).get("arguments") or "{}")
        try:
            arguments = json.loads(raw_arguments)
        except json.JSONDecodeError as exc:
            raise ValueError(f"DBT native-tool arguments were not JSON for {action!r}.") from exc
        if action not in {"list_files", "search_project", "read_file", "write_file", "query_duckdb", "run_dbt", "finish"} or not isinstance(arguments, dict):
            raise ValueError(f"DBT native-tool response selected an unavailable action: {action!r}.")
        return {"action": action, "arguments": arguments, "tool_call": call}, self._usage(payload), message

    @staticmethod
    def _usage(payload: dict[str, Any]) -> dict[str, int]:
        usage_data = payload.get("usage") or {}
        prompt_details = usage_data.get("prompt_tokens_details") or {}
        return {
            "input_tokens": int(usage_data.get("prompt_tokens") or 0),
            "output_tokens": int(usage_data.get("completion_tokens") or 0),
            "cached_input_tokens": int(prompt_details.get("cached_tokens") or 0),
        }

    def _request_action_once(
        self,
        messages: list[dict[str, str]],
        allowed_actions: set[str],
        *,
        max_tokens: int | None = 1600,
        provider_json_mode: bool = True,
        timeout_seconds: float | None = None,
    ) -> tuple[dict[str, Any], dict[str, int]]:
        """Ask for one workspace action without importing SQL-specific prompts."""

        request_body: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": 0,
        }
        if max_tokens is not None:
            request_body["max_tokens"] = max_tokens
        if provider_json_mode:
            request_body["response_format"] = {"type": "json_object"}
        response = None
        for transport_attempt in range(self.transport_retries + 1):
            try:
                response = requests.post(
                    f"{self.api_base.rstrip('/')}/chat/completions",
                    headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
                    json=request_body,
                    timeout=timeout_seconds or self.request_timeout_seconds,
                )
            except requests.RequestException as exc:
                # A read timeout can occur after the gateway accepted and
                # charged the request. Retrying it would duplicate model work.
                # Only retry an explicit connect timeout, where no HTTP
                # session was established and the request was not delivered.
                retryable_connection_failure = isinstance(exc, requests.ConnectTimeout)
                if transport_attempt >= self.transport_retries:
                    raise RuntimeError(f"DBT project-action model connection failure: {exc}") from exc
                if not retryable_connection_failure:
                    raise RuntimeError(f"DBT project-action model connection failure: {exc}") from exc
                self.runtime_metadata["transport_retry_count"] = (
                    int(self.runtime_metadata.get("transport_retry_count") or 0) + 1
                )
                time.sleep(min(2 ** transport_attempt, 8))
                continue
            if response.status_code not in {429, 500, 502, 503, 504, 524} or transport_attempt >= self.transport_retries:
                break
            self.runtime_metadata["transport_retry_count"] = (
                int(self.runtime_metadata.get("transport_retry_count") or 0) + 1
            )
            time.sleep(min(2 ** transport_attempt, 8))
        if response is None:
            raise RuntimeError("DBT project-action model request did not produce a response.")
        if response.status_code >= 400:
            raise RuntimeError(f"DBT project-action model error {response.status_code}: {response.text[-1000:]}")
        payload = response.json()
        self.runtime_metadata["_last_invalid_usage"] = self._usage(payload)
        message = (payload.get("choices") or [{}])[0].get("message") or {}
        # Some compatible gateways put Claude's emitted JSON in a reasoning
        # field and leave content blank. Treat either public text channel as
        # the action response, rather than converting it into an empty action.
        def public_text(value: Any) -> str:
            if isinstance(value, str):
                return value.strip()
            if isinstance(value, list):
                return "\n".join(
                    str(item.get("text") or "").strip()
                    for item in value
                    if isinstance(item, dict) and str(item.get("text") or "").strip()
                )
            return ""

        content = (public_text(message.get("content")) or public_text(message.get("reasoning_content"))
                   or public_text(message.get("reasoning")))
        if not content:
            raise ValueError(
                "DBT project-action response was empty; message fields were: "
                + ", ".join(sorted(str(key) for key in message))
            )
        fenced = re.search(r"```(?:json)?\\s*(\\{.*?\\})\\s*```", content, flags=re.IGNORECASE | re.DOTALL)
        candidate = fenced.group(1) if fenced else content
        try:
            decision = json.loads(candidate)
        except json.JSONDecodeError:
            # Some OpenAI-compatible gateways prepend a one-line explanation
            # despite json_object mode. Accept one embedded JSON object, while
            # retaining the same strict action and argument validation below.
            start = content.find("{")
            try:
                decision, _ = json.JSONDecoder().raw_decode(content[start:]) if start >= 0 else ({}, 0)
            except json.JSONDecodeError as exc:
                raise ValueError(f"DBT project-action response was not JSON: {content[:300]!r}") from exc
        if not isinstance(decision, dict):
            raise ValueError("DBT project-action response must be a JSON object.")
        action = str(decision.get("action") or "").strip()
        arguments = decision.get("arguments") or {}
        if action not in allowed_actions or not isinstance(arguments, dict):
            raise ValueError(
                "DBT project-action response selected an unavailable action or invalid arguments: "
                f"action={action!r}, arguments_type={type(arguments).__name__}."
            )
        return {"action": action, "arguments": arguments}, self.runtime_metadata.pop("_last_invalid_usage")

    def _request_action(
        self,
        messages: list[dict[str, str]],
        allowed_actions: set[str],
        *,
        max_tokens: int | None = 1600,
        provider_json_mode: bool = True,
        format_retries: int = 0,
        timeout_seconds: float | None = None,
    ) -> tuple[dict[str, Any], dict[str, int]]:
        """Request one action, retrying only an empty or malformed protocol response."""

        accumulated = {"input_tokens": 0, "output_tokens": 0, "cached_input_tokens": 0}
        for attempt in range(format_retries + 1):
            try:
                decision, usage = self._request_action_once(
                    messages,
                    allowed_actions,
                    max_tokens=max_tokens,
                    provider_json_mode=provider_json_mode,
                    timeout_seconds=timeout_seconds,
                )
            except ValueError as error:
                invalid_usage = self.runtime_metadata.pop("_last_invalid_usage", {})
                for key in accumulated:
                    accumulated[key] += int(invalid_usage.get(key) or 0)
                if attempt >= format_retries:
                    error.usage = dict(accumulated)
                    self.runtime_metadata['failed_action_protocol_usage'] = dict(accumulated)
                    raise
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "Protocol retry: respond with exactly one JSON object of the form "
                            '{"action":"one allowed action","arguments":{...}}. Do not include prose.'
                        ),
                    }
                )
                continue
            for key in accumulated:
                accumulated[key] += int(usage.get(key) or 0)
            return decision, accumulated
        raise RuntimeError("Unreachable DBT action retry state.")

    def _delivery_feedback(self, workspace: Path) -> dict | None:
        if self.delivery_contract is None:
            return None
        from tableflow.extraction.core.delivery_contract import check_delivery
        report = check_delivery(workspace, self.delivery_contract)
        self.runtime_metadata['delivery_validation'] = report
        if report['status'] == 'passed':
            return None
        return {'success': False, 'error_type': 'delivery_contract_not_satisfied', 'delivery_validation': report,
                'instruction': 'Create or materialize the explicitly required artifacts within the remaining budget. '
                               'Do not remove requirements or claim missing tables exist.'}

    def _run_native_tools(self, task: Spider2DbtTask, *, workspace: Path) -> tuple[str, dict[str, int], list[dict[str, Any]]]:
        """Use provider-native tool calls for project work, not text JSON actions."""

        history: list[dict[str, Any]] = []
        self.runtime_metadata["last_actions"] = history
        usage = {"input_tokens": 0, "output_tokens": 0, "cached_input_tokens": 0}
        messages: list[dict[str, Any]] = [
            {
                "role": "system",
                "content": (
                    "You are an autonomous DBT project agent. Work only inside the isolated public project exposed by tools. "
                    "Inspect TASK.md and relevant files, edit source/configuration files as needed, and use dbt to validate. "
                    "Use the provided tools rather than describing commands or proposed edits in prose. "
                    "Never read files outside the project, and call finish only after validation."
                ),
            },
            {
                "role": "user",
                "content": json.dumps(
                    {
                        "objective": task.instruction,
                        "project_file_inventory": _inventory(workspace),
                        "completion_rule": "After validating the changed deliverable with dbt, call finish with its primary relative path.",
                    },
                    ensure_ascii=False,
                ),
            },
        ]
        for step in range(1, self.max_turns + 1):
            decision, turn_usage, assistant_message = self._request_native_tools(messages)
            for key in usage:
                usage[key] += int(turn_usage.get(key) or 0)
            self.runtime_metadata["last_usage"] = dict(usage)
            self.runtime_metadata["resolved_model"] = self.model
            self.runtime_metadata["tool_protocol"] = "chat_completions_native_tools"
            action = str(decision["action"])
            arguments = dict(decision["arguments"])
            if action == "finish":
                delivery = self._delivery_feedback(workspace)
                if delivery is None:
                    return str(arguments.get("path") or ""), usage, history
                event = {"step": step, "action": action, "arguments": arguments, "response": delivery}
                history.append(event)
                call = decision.get("tool_call")
                if call:
                    messages.append({"role": "assistant", "content": assistant_message.get("content") or "", "tool_calls": [call]})
                    messages.append({"role": "tool", "tool_call_id": call["id"], "content": json.dumps(event)})
                else:
                    messages.append({"role": "assistant", "content": assistant_message.get("content") or ""})
                    messages.append({"role": "user", "content": "Delivery check:\n" + json.dumps(event)})
                continue
            try:
                if action == "list_files":
                    response = self._list_files(workspace, arguments)
                elif action == "search_project":
                    response = self._search_project(workspace, arguments)
                elif action == "read_file":
                    response = self._read(workspace, arguments)
                elif action == "write_file":
                    response = self._write(workspace, arguments)
                elif action == "query_duckdb":
                    response = self._query_duckdb(workspace, arguments)
                elif action == "run_dbt":
                    response = self._run_dbt(workspace, arguments)
                else:
                    response = {"success": False, "error": f"Unsupported action: {action}"}
            except (OSError, ValueError, duckdb.Error, subprocess.TimeoutExpired) as exc:
                response = {"success": False, "error": str(exc)}
            event = {"step": step, "action": action, "arguments": arguments, "response": response}
            history.append(event)
            tool_call = decision.get("tool_call") or {}
            call_id = str(tool_call.get("id") or f"call_{step}")
            # The runner intentionally executes one bounded action per turn.
            # Return only that call to keep the provider's tool-call transcript
            # structurally complete when it proposes several calls at once.
            messages.append(
                {
                    "role": "assistant",
                    "content": assistant_message.get("content") or "",
                    "tool_calls": [tool_call],
                }
            )
            messages.append({"role": "tool", "tool_call_id": call_id, "content": json.dumps(event, ensure_ascii=False)})
        self.runtime_metadata["last_actions"] = history[-8:]
        self.runtime_metadata["last_usage"] = usage
        self.runtime_metadata["step_budget_exhausted"] = True
        self.runtime_metadata["last_actions"] = history[-8:]
        self.runtime_metadata["last_usage"] = usage
        return "", usage, history

    def run(self, task: Spider2DbtTask, *, workspace: Path) -> tuple[str, dict[str, int], list[dict[str, Any]]]:
        for key in ("last_actions", "dbt_materialization_checkpoint", "last_dbt_materialization_attempt", "step_budget_exhausted"):
            self.runtime_metadata.pop(key, None)
        self.runtime_metadata["initial_dbt_inputs"] = _materialization_revision(
            _snapshot(workspace, include_databases=False))["inputs"]
        if self.agent_mode == "native_tools":
            return self._run_native_tools(task, workspace=workspace)
        history: list[dict[str, Any]] = []
        self.runtime_metadata["last_actions"] = history
        deadline = time.monotonic() + self.task_timeout_seconds if self.task_timeout_seconds is not None else None
        usage = {"input_tokens": 0, "output_tokens": 0, "cached_input_tokens": 0}
        action_descriptions = {
            "read_file": "Read one relative project file: {path}.",
            "write_file": "Create or overwrite a relative dbt source/config/documentation/seed file: {path, content}.",
            "query_duckdb": "Run one read-only DuckDB statement to inspect schemas, source rows, or generated models: {sql, database, limit}.",
            "run_dbt": "Run one validated dbt command: {command, options}; command is parse, compile, run, test, build, deps, or debug and options is an optional string array such as [\"--select\", \"model_name\"].",
            "finish": "Finish with the relative path of the primary changed deliverable: {path}.",
        }
        if self.agent_mode == "project_actions":
            # This is the full project-action surface. It keeps the gateway's
            # proven JSON protocol while letting the model discover a project
            # instead of guessing its files from the initial inventory.
            action_descriptions.update(
                {
                    "list_files": "List public files under a relative directory: {path, limit}.",
                    "search_project": "Search public project text files: {query, path, limit}.",
                }
            )
        initial_inventory: Any = _inventory(workspace)
        if self.agent_mode == "project_actions":
            # The full tool surface makes a full recursive listing redundant.
            # A compact starting point lowers first-turn latency, then the
            # model can inspect exactly the files needed for this task.
            initial_inventory = ["TASK.md", "dbt_project.yml", "profiles.yml"]
        messages = [
            {
                "role": "system",
                "content": (
                    "You are an autonomous data engineer solving an unfinished DBT data-transformation project. "
                    "Work only inside the provided isolated project. Read TASK.md, YAML model definitions, and relevant SQL first. "
                    "Do not inspect dbt_packages or dependency sources unless TASK.md explicitly requires them. "
                    "Use read-only DuckDB queries to understand source data. Implement the required transformations in SQL model files; "
                    "a prose answer or documentation file is not a completed DBT task. Do not modify YAML to evade its contract. "
                    "Run dbt to materialize the models and inspect the generated database before finishing. "
                    f"You have {self.max_turns} actions. Complete necessary inspection by action {max(4, self.max_turns // 4)}, "
                    "then write the required SQL models; batch directly relevant reads when possible. "
                    "In the final quarter of the action budget, stop discovering new files "
                    "and prioritize dbt validation, focused repair, and finish with the best runnable SQL deliverable. "
                    "Return exactly one JSON object: {\"action\": allowed action, \"arguments\": object}. "
                    "Do not answer with prose or SQL outside write_file."
                ),
            },
            {
                "role": "user",
                "content": json.dumps(
                    {
                        "objective": task.instruction,
                        "project_file_inventory": initial_inventory,
                        "allowed_actions": action_descriptions,
                        "completion_rule": (
                            "Complete the missing or unfinished SQL models described by the existing YAML, then execute an effective "
                            "dbt run or build after the final SQL edit. Verify the generated model in DuckDB. Only then call finish with "
                            "the primary changed SQL path; the runner submits the resulting task DuckDB database."
                        ),
                    },
                    ensure_ascii=False,
                ),
            },
        ]
        turn_limit = self.max_turns
        grace_used = False
        discovery_limit = max(4, self.max_turns // 4)
        final_window = max(4, self.max_turns // 4)
        validation_start = max(discovery_limit + 1, self.max_turns - final_window + 1)
        self.runtime_metadata["completion_grace_used"] = False
        for step in range(1, self.max_turns + self.completion_grace_turns + 1):
            if step > turn_limit:
                break
            remaining = deadline - time.monotonic() if deadline is not None else None
            if remaining is not None and remaining <= 0:
                raise RuntimeError(f"Our DBT task exceeded the shared {self.task_timeout_seconds:.0f}-second deadline.")
            if step == discovery_limit + 1:
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            f"Budget milestone: exploration is complete after {discovery_limit} actions. "
                            "Now write the required SQL deliverable; do not continue broad inspection."
                        ),
                    }
                )
            elif step == validation_start:
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            f"Final-action phase: only {self.max_turns - step + 1} core actions remain. "
                            "Do not inspect new files. Run dbt, make focused repairs, and finish with the best runnable SQL path."
                        ),
                    }
                )
            decision, turn_usage = self._request_action(
                messages,
                set(action_descriptions),
                # DBT SQL edits regularly exceed 900 tokens. A truncated
                # write_file action is invalid JSON rather than a meaningful
                # model decision, so allow one complete action payload.
                max_tokens=self.max_action_tokens if self.agent_mode == "project_actions" else 1600,
                # The project-action protocol is also a one-object JSON
                # protocol.  Request provider-enforced JSON whenever the
                # gateway supports the standard OpenAI-compatible mode;
                # otherwise a model can return a valid prose explanation
                # instead of an executable workspace action.
                provider_json_mode=(
                    self.provider_json_mode
                    and self.agent_mode in {"legacy_json", "project_actions"}
                ),
                format_retries=2 if self.agent_mode == "project_actions" else 0,
                timeout_seconds=(
                    min(self.request_timeout_seconds, remaining)
                    if remaining is not None
                    else self.request_timeout_seconds
                ),
            )
            for key in usage:
                usage[key] += int(turn_usage.get(key) or 0)
            self.runtime_metadata["last_usage"] = dict(usage)
            self.runtime_metadata["resolved_model"] = self.model
            action = str(decision["action"])
            arguments = dict(decision["arguments"])
            if action == "finish":
                delivery = self._delivery_feedback(workspace)
                if delivery is not None:
                    history.append({"step": step, "action": action, "arguments": arguments, "response": delivery})
                    messages.append({"role": "user", "content": "Delivery check:\n" + json.dumps(history[-1])})
                    continue
                if self.agent_mode == "project_actions":
                    sql_writes = [
                        event for event in history
                        if event.get("action") == "write_file"
                        and str((event.get("arguments") or {}).get("path") or "").lower().endswith(".sql")
                        and bool((event.get("response") or {}).get("success"))
                    ]
                    last_sql_step = max((int(event.get("step") or 0) for event in sql_writes), default=0)
                    materializations = [
                        event for event in history
                        if event.get("action") == "run_dbt"
                        and str((event.get("arguments") or {}).get("command") or "").lower() in {"run", "build"}
                        and bool((event.get("response") or {}).get("validation_success"))
                        and int(event.get("step") or 0) > last_sql_step
                    ]
                    if not sql_writes or not materializations:
                        response = {
                            "success": False,
                            "error": (
                                "DBT completion requires at least one SQL model edit and a non-empty successful dbt run/build "
                                "after the final SQL edit. Continue working; documentation alone is not a DBT deliverable."
                            ),
                        }
                        history.append({"step": step, "action": action, "arguments": arguments, "response": response})
                        messages.append({"role": "user", "content": "Tool result:\n" + json.dumps(history[-1], ensure_ascii=False)})
                        if step == self.max_turns and sql_writes and self.completion_grace_turns > 0:
                            turn_limit += self.completion_grace_turns
                            grace_used = True
                            self.runtime_metadata["completion_grace_used"] = True
                        continue
                return str(arguments.get("path") or ""), usage, history
            try:
                if action == "read_file":
                    response = self._read(workspace, arguments)
                elif action == "list_files":
                    response = self._list_files(workspace, arguments)
                elif action == "search_project":
                    response = self._search_project(workspace, arguments)
                elif action == "write_file":
                    response = self._write(workspace, arguments)
                elif action == "query_duckdb":
                    response = self._query_duckdb(workspace, arguments)
                elif action == "run_dbt":
                    duplicate = self._is_redundant_dbt_command(history, arguments)
                    if duplicate:
                        response = {
                            "success": False,
                            "error": "This exact dbt command was already run. Inspect its prior result or choose a different validation.",
                        }
                    else:
                        response = self._run_dbt(workspace, arguments)
                else:
                    response = {"success": False, "error": f"Unsupported action: {action}"}
            except (OSError, ValueError, duckdb.Error, subprocess.TimeoutExpired) as exc:
                response = {"success": False, "error": str(exc)}
            history.append({"step": step, "action": action, "arguments": arguments, "response": response})
            messages.append({"role": "user", "content": "Tool result:\n" + json.dumps(history[-1], ensure_ascii=False)})
            if step == self.max_turns and self.completion_grace_turns > 0:
                sql_writes = [
                    event for event in history
                    if event.get("action") == "write_file"
                    and str((event.get("arguments") or {}).get("path") or "").lower().endswith(".sql")
                    and bool((event.get("response") or {}).get("success"))
                ]
                last_sql_step = max((int(event.get("step") or 0) for event in sql_writes), default=0)
                materialized_after_edit = any(
                    event.get("action") == "run_dbt"
                    and str((event.get("arguments") or {}).get("command") or "").lower() in {"run", "build"}
                    and bool((event.get("response") or {}).get("validation_success"))
                    and int(event.get("step") or 0) > last_sql_step
                    for event in history
                )
                if sql_writes and not materialized_after_edit:
                    turn_limit += self.completion_grace_turns
                    grace_used = True
                    self.runtime_metadata["completion_grace_used"] = True
        self.runtime_metadata["completion_grace_used"] = grace_used
        self.runtime_metadata["last_actions"] = history[-8:]
        self.runtime_metadata["last_usage"] = usage
        exhausted_turns = self.max_turns + (self.completion_grace_turns if grace_used else 0)
        self.runtime_metadata["step_budget_exhausted"] = True
        self.runtime_metadata["exhausted_turns"] = exhausted_turns
        return "", usage, history


def claude_code_generator(
    *, model: str, api_base: str, api_key: str, dbt_executable: str = "dbt",
    timeout_seconds: float = 1800.0, max_turns: int = 20,
) -> HeadlessDbtGenerator:
    claude_api_base = os.getenv("SPIDER2_DBT_CLAUDE_API_BASE") or api_base
    return HeadlessDbtGenerator(
        backend_name="claude-code", executable=os.getenv("SPIDER2_DBT_CLAUDE_EXECUTABLE", "claude"),
        model=model, api_base=claude_api_base, api_key=api_key, dbt_executable=dbt_executable,
        timeout_seconds=timeout_seconds, max_turns=max_turns,
        command_args=("-p", "--output-format", "json", "--model", "{model}", "--permission-mode", "bypassPermissions"),
    )


def codex_generator(
    *, model: str, api_base: str, api_key: str, dbt_executable: str = "dbt",
    timeout_seconds: float = 1800.0, max_turns: int = 20,
    workspace_catalog_path: str | Path | None = None,
) -> HeadlessDbtGenerator:
    # Some gateways implement chat completions but not Codex's Responses API.
    # A localhost bridge can translate that protocol without changing the task
    # or the upstream model. The direct gateway remains the default.
    codex_api_base = os.getenv("SPIDER2_DBT_CODEX_API_BASE") or api_base
    extra = ()
    if workspace_catalog_path is not None:
        catalog = Path(workspace_catalog_path).resolve(strict=True)
        entries = json.loads(catalog.read_text(encoding='utf-8'))['models']
        selected = [item for item in entries if item.get('slug') == model]
        if (len(selected) != 1 or selected[0].get('shell_type') != 'shell_command'
                or selected[0].get('tool_mode') != 'default_tools'):
            raise ValueError('The explicit workspace model catalog must expose the selected model native shell.')
        extra = ('-c', 'model_catalog_json=' + json.dumps(str(catalog)), '-c', 'web_search="disabled"')
    generator = HeadlessDbtGenerator(
        backend_name="codex", executable=os.getenv("SPIDER2_DBT_CODEX_EXECUTABLE", "codex"),
        model=model, api_base=codex_api_base, api_key=api_key, dbt_executable=dbt_executable,
        timeout_seconds=timeout_seconds, max_turns=max_turns,
        command_args=(
            "exec", "--json", "--model", "{model}", "-c", "model_provider=tableflow_gateway",
            "-c", "model_providers.tableflow_gateway.name=TableFlowGateway",
            "-c", "model_providers.tableflow_gateway.base_url={api_base}",
            "-c", "model_providers.tableflow_gateway.env_key=OPENAI_API_KEY",
            "-c", "model_providers.tableflow_gateway.wire_api=responses",
            "-c", "model_providers.tableflow_gateway.requires_openai_auth=false",
            # Keep the headless benchmark independent of desktop plugins and
            # connected apps. They add unrelated tools and can inflate every
            # request by hundreds of thousands of tokens.
            "--disable", "apps", "--disable", "plugins", "--disable", "remote_plugin",
            "--disable", "multi_agent", "--disable", "image_generation",
            # ``--approve-for-me`` is Codex's non-interactive workspace-write
            # policy. It cannot be combined with ``--sandbox`` in Codex 0.147.
            "--approve-for-me", "--skip-git-repo-check", "--ephemeral", "--ignore-user-config", "--ignore-rules",
        ) + extra,
    )
    if workspace_catalog_path is not None:
        generator.runtime_metadata['workspace_model_catalog_sha256'] = hashlib.sha256(catalog.read_bytes()).hexdigest()
    return generator


def write_codex_workspace_catalog(path: str | Path, *, model: str) -> Path:
    """Explicit local metadata for custom providers that skip remote model discovery."""
    from ..bird_interact.codex_responses_bridge import _codex_model_entry
    path = Path(path).resolve()
    body = json.dumps({'models': [_codex_model_entry(model, enable_workspace_tools=True)]},
                      sort_keys=True, indent=2).encode('utf-8')
    if path.exists():
        if path.read_bytes() != body:
            raise ValueError('Refusing to replace a different frozen model catalog.')
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('xb') as handle:
        handle.write(body)
    return path


def _select_deliverable(workspace: Path, requested: str, changed: list[str]) -> str:
    """Select the public artifact expected by the DBT evaluator.

    Every official DBT task is scored by comparing the final local DuckDB
    database. SQL source is useful in the trace but is not itself a DBT
    submission artifact, because the scorer would interpret a .sql file as a
    standalone BigQuery query.
    """

    changed_set = {path.casefold() for path in changed}
    databases = sorted(
        path
        for path in workspace.glob("*.duckdb")
        if path.is_file() and str(path.relative_to(workspace)).replace("\\", "/").casefold() in changed_set
    )
    if len(databases) == 1:
        return str(databases[0].relative_to(workspace)).replace("\\", "/")
    return ""


def _provided_deliverable(workspace, requested, before, generator):
    """Accept an unchanged source only under the explicit no-model baseline mode."""
    receipt = generator.runtime_metadata.get('provided_database_delivery')
    if not receipt:
        return ''
    if (getattr(generator, 'provided_completion_mode', 'off') != 'all_missing'
            or receipt.get('status') != 'ready' or receipt.get('origin') != 'provided_at_start'
            or receipt.get('mechanism') != 'provided_input_database_reuse_baseline'
            or not receipt.get('covered_models') or requested != receipt.get('path')):
        raise ValueError('Unverified unchanged provided-database delivery.')
    path = _safe_relative(workspace, requested)
    digest = receipt.get('sha256')
    if (not isinstance(digest, str) or not re.fullmatch('[0-9a-f]{64}', digest)
            or path.parent != workspace or path.suffix.lower() != '.duckdb'
            or before.get(requested) != b'sha256:' + bytes.fromhex(digest)):
        raise ValueError('Provided-database identity does not match the initial workspace snapshot.')
    with path.open('rb') as stream:
        if hashlib.file_digest(stream, 'sha256').hexdigest() != digest:
            raise ValueError('Provided database was modified after coverage planning.')
    for name, expected in receipt.get('public_file_hashes', {}).items():
        source = _safe_relative(workspace, name)
        with source.open('rb') as stream:
            if hashlib.file_digest(stream, 'sha256').hexdigest() != expected:
                raise ValueError('Public coverage contract changed after planning.')
    return requested


def _dbt_materialization_evidence(workspace: Path, previous_results: str | None,
                                pending: Sequence[str], selected: Sequence[str]) -> dict[str, Any]:
    """Distinguish fresh model outputs from tests failing after those outputs."""
    result = {"verified": False, "reason": "missing_or_stale_execution_artifacts"}
    try:
        result_file = workspace / 'target/run_results.json'
        raw = result_file.read_bytes()
        if hashlib.sha256(raw).hexdigest() == previous_results:
            return result
        execution = json.loads(raw)
        manifest = json.loads((workspace / 'target/manifest.json').read_text(encoding='utf-8'))
        invocation = execution['metadata']['invocation_id']
        if not invocation or invocation != manifest['metadata']['invocation_id']:
            return result
        nodes = manifest['nodes']
        eligible = {uid for uid, node in nodes.items() if node.get('resource_type') in {'model', 'seed'}
                    and node.get('config', {}).get('enabled') is not False
                    and node.get('config', {}).get('materialized') != 'ephemeral'}
        if selected:
            paths = {name.replace('\\', '/').casefold() for name in pending}
            roots = {uid for uid, node in nodes.items()
                     if str(node.get('original_file_path', '')).replace('\\', '/').casefold() in paths}
            covered_paths = {str(nodes[uid].get('original_file_path', '')).replace('\\', '/').casefold() for uid in roots}
            if not paths.issubset(covered_paths):
                return {**result, 'reason': 'pending_paths_not_in_manifest'}
            closure = set(roots)
            while True:
                children = {uid for uid, node in nodes.items()
                            if set(node.get('depends_on', {}).get('nodes', [])) & closure}
                added = children - closure
                if not added:
                    break
                closure.update(added)
            required = eligible & closure
        else:
            required = eligible
        statuses = {row['unique_id']: row['status'] for row in execution['results']}
        verified = bool(required) and all(statuses.get(uid) == 'success' for uid in required)
        return {'verified': verified, 'reason': 'required_outputs_materialized' if verified else 'required_output_failed_or_unexecuted',
                'invocation_id': invocation,
                'required_outputs': {nodes[uid]['original_file_path']: statuses.get(uid, 'not_executed') for uid in sorted(required)},
                'failed_tests': [row['unique_id'] for row in execution['results']
                                 if nodes.get(row['unique_id'], {}).get('resource_type') == 'test'
                                 and row['status'] not in {'success', 'pass', 'warn'}]}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return result


def _harness_finalize_candidate(
    workspace: Path,
    *,
    before: Mapping[str, bytes],
    dbt_executable: str,
    materialization_checkpoint: Mapping[str, Any] | None = None,
    materialization_attempt: Mapping[str, Any] | None = None,
    initial_inputs: Mapping[str, str] | None = None,
) -> tuple[list[str], dict[str, Any]]:
    """Materialize existing agent edits once without changing their content."""

    current = _snapshot(workspace)
    changed = sorted(path for path, content in current.items() if before.get(path) != content)
    revision = _materialization_revision(current)
    stale = _recorded_materialization_is_stale(materialization_checkpoint, revision, materialization_attempt)
    if any(path.casefold().endswith(".duckdb") for path in changed) and not stale:
        return changed, {"attempted": False, "reason": "candidate_database_already_changed",
                         "revision_evidence": "no_changes_since_recorded_dbt_run"
                         if _valid_materialization_checkpoint(materialization_checkpoint) else "unavailable"}
    original_inputs = dict(initial_inputs) if initial_inputs is not None else _materialization_revision(before)["inputs"]
    if original_inputs == revision["inputs"] and not stale:
        return changed, {"attempted": False, "reason": "no_materializable_agent_edit"}
    reference = (materialization_checkpoint["inputs"]
                 if stale and (materialization_checkpoint or {}).get("coverage") == "full_project" else original_inputs)
    invocation = materialization_attempt or (materialization_checkpoint or {}).get("invocation") or {}
    refresh_options = _refresh_dbt_options(invocation.get("options", (materialization_checkpoint or {}).get("dbt_options", []))) if stale else []
    pending = sorted(name for name in reference.keys() | revision["inputs"].keys()
                     if reference.get(name) != revision["inputs"].get(name))
    # A post-build model edit needs its descendants rebuilt, not unrelated
    # models with pre-existing errors. Macro/config/deletion changes use a full run.
    selected = (["path:" + name + "+" for name in pending]
                if pending and all(name.startswith("models/")
                    and Path(name).suffix.lower() in {".sql", ".py"}
                    and (workspace / name).is_file() for name in pending) else [])
    command = 'build' if invocation.get('command') == 'build' or any(name.lower().endswith('.csv') for name in pending) else 'run'
    environment = os.environ.copy()
    environment.update({"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"})
    dependency_sync: dict[str, Any] | None = None
    dependency_manifests = {"packages.yml", "dependencies.yml", "package-lock.yml"}
    if any((workspace / name).is_file() for name in dependency_manifests):
        deps = subprocess.run(
            [
                dbt_executable,
                "deps",
                "--project-dir",
                str(workspace),
                "--profiles-dir",
                str(workspace),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=workspace,
            timeout=180,
            check=False,
            env=environment,
        )
        dependency_sync = {
            "command": "dbt deps",
            "returncode": deps.returncode,
            "success": deps.returncode == 0,
            "output_tail": ((deps.stdout or "") + "\n" + (deps.stderr or ""))[-1500:],
        }
    results_file = workspace / 'target/run_results.json'
    previous_results = hashlib.sha256(results_file.read_bytes()).hexdigest() if results_file.is_file() else None
    inputs_at_build = _materialization_revision(_snapshot(workspace, include_databases=False))["inputs"]
    completed = subprocess.run(
        [
            dbt_executable,
            command,
            *refresh_options,
            *(["--select", *selected] if selected else []),
            "--project-dir",
            str(workspace),
            "--profiles-dir",
            str(workspace),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=workspace,
        timeout=180,
        check=False,
        env=environment,
    )
    changed = _changed_files(before, workspace)
    validation_success = completed.returncode == 0 and 'nothing to do' not in ((completed.stdout or '') + (completed.stderr or '')).casefold()
    materialization = _dbt_materialization_evidence(workspace, previous_results, pending, selected)
    inputs_unchanged = inputs_at_build == _materialization_revision(_snapshot(workspace, include_databases=False))["inputs"]
    if not inputs_unchanged:
        materialization = {'verified': False, 'reason': 'source_changed_during_build'}
    return changed, {
        "attempted": True,
        "command": "dbt " + command,
        "returncode": completed.returncode,
        "success": inputs_unchanged and (validation_success or materialization['verified']),
        "validation_success": validation_success,
        "materialization_evidence": materialization,
        "stale_recorded_materialization": stale,
        "selection": selected,
        "preserved_options": refresh_options,
        "pending_source_files": pending,
        "output_tail": ((completed.stdout or "") + "\n" + (completed.stderr or ""))[-3000:],
        "dependency_sync": dependency_sync,
    }


def _append_record(path: Path, record: DbtRunRecord) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record.to_dict(), ensure_ascii=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def write_submission_metadata(records: Sequence[DbtRunRecord], submission_dir: str | Path) -> Path:
    """Write the exact public submission index expected by the official scorer.

    Agent traces remain in the run JSONL. This index intentionally contains
    only public task identifiers and the files selected by the agent.
    """

    submission = Path(submission_dir)
    submission.mkdir(parents=True, exist_ok=True)
    destination = submission / "results_metadata.jsonl"
    # The resumable runner invokes this once per task. Preserve earlier valid
    # submissions rather than replacing the index with the latest task only.
    rows_by_id: dict[str, dict[str, str]] = {}
    if destination.is_file():
        for raw in destination.read_text(encoding="utf-8").splitlines():
            if not raw.strip():
                continue
            row = json.loads(raw)
            task_id = str(row.get("instance_id") or "")
            if task_id and row.get("answer_or_path"):
                rows_by_id[task_id] = {
                    "instance_id": task_id,
                    "answer_or_path": str(row["answer_or_path"]),
                    "answer_type": str(row.get("answer_type") or "file"),
                }
    for record in records:
        if record.error_class is None and record.answer_or_path:
            rows_by_id[record.task_id] = {
                "instance_id": record.task_id,
                "answer_or_path": record.answer_or_path,
                "answer_type": record.answer_type,
            }
    rows = [rows_by_id[task_id] for task_id in sorted(rows_by_id)]
    with destination.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    return destination


def _completed(
    path: Path, *, max_infra_retries: int = 2, retryable_agent_error_fragments: Sequence[str] = (),
) -> dict[tuple[str, str, str, str], DbtRunRecord]:
    if max_infra_retries < 0:
        raise ValueError("max_infra_retries must be non-negative.")
    rows: dict[tuple[str, str, str, str], DbtRunRecord] = {}
    infra_attempts: dict[tuple[str, str, str, str], list[DbtRunRecord]] = {}
    if not path.is_file():
        return rows
    retryable_fragments = tuple(fragment.lower() for fragment in retryable_agent_error_fragments)
    for raw in path.read_text(encoding="utf-8").splitlines():
        if raw.strip():
            record = DbtRunRecord(**json.loads(raw))
            key = (record.backend, record.model, record.run_id, record.task_id)
            is_retryable_agent_timeout = (
                record.error_class == "agent_failure"
                and any(fragment in (record.error or "").lower() for fragment in retryable_fragments)
            )
            if record.error_class == "infra_failure" or is_retryable_agent_timeout:
                infra_attempts.setdefault(key, []).append(record)
            else:
                rows[key] = record
    max_infra_attempts = max_infra_retries + 1
    for key, attempts in infra_attempts.items():
        if key not in rows and len(attempts) >= max_infra_attempts:
            rows[key] = attempts[-1]
    return rows


def run_tasks(
    *, data_path: str | Path, spider2_dbt_root: str | Path, task_ids: Sequence[str], generator: DbtProjectGenerator,
    output_path: str | Path, run_id: str, submission_dir: str | Path, resume: bool = False,
    max_infra_retries: int = 2,
    retryable_agent_error_fragments: Sequence[str] = (),
) -> list[DbtRunRecord]:
    """Run task-isolated edits and emit scorer-compatible candidate files."""

    tasks = {task.instance_id: task for task in load_tasks(data_path)}
    unknown = sorted(set(task_ids).difference(tasks))
    if unknown:
        raise ValueError(f"Unknown Spider2-DBT task IDs: {unknown[:3]}")
    output = Path(output_path)
    submission = Path(submission_dir)
    completed = (
        _completed(
            output,
            max_infra_retries=max_infra_retries,
            retryable_agent_error_fragments=retryable_agent_error_fragments,
        )
        if resume
        else {}
    )
    records: list[DbtRunRecord] = []
    for task_id in task_ids:
        key = (generator.backend_name, generator.model, run_id, task_id)
        if key in completed:
            records.append(completed[key])
            continue
        task = tasks[task_id]
        started = time.monotonic()
        before: dict[str, bytes] = {}
        changed: list[str] = []
        generator.runtime_metadata.pop("last_usage", None)
        generator.runtime_metadata.pop("provided_database_delivery", None)
        generator.runtime_metadata.pop("dbt_materialization_checkpoint", None)
        generator.runtime_metadata.pop("last_dbt_materialization_attempt", None)
        generator.runtime_metadata.pop("initial_dbt_inputs", None)
        generator.runtime_metadata.pop("last_actions", None)
        generator.runtime_metadata.pop("step_budget_exhausted", None)
        try:
            with tempfile.TemporaryDirectory(prefix="tableflow-spider2-dbt-") as directory:
                workspace = materialize_public_workspace(task, spider2_dbt_root=spider2_dbt_root, workspace=Path(directory) / "project")
                before = _snapshot(workspace)
                requested, usage, actions = generator.run(task, workspace=workspace)
                changed = _changed_files(before, workspace)
                provided = _provided_deliverable(workspace, requested, before, generator)
                budget = generator.runtime_metadata.get("model_step_budget")
                budget_exhausted = bool(generator.runtime_metadata.get("step_budget_exhausted")) or (
                    isinstance(budget, Mapping) and bool(budget.get("exhausted"))
                )
                candidate_already_changed = any(path.casefold().endswith(".duckdb") for path in changed)
                checkpoint = generator.runtime_metadata.get("dbt_materialization_checkpoint")
                attempt = generator.runtime_metadata.get("last_dbt_materialization_attempt")
                stale = _recorded_materialization_is_stale(checkpoint, _materialization_revision(_snapshot(workspace)), attempt)
                if not provided and (budget_exhausted or not candidate_already_changed or stale):
                    changed, finalization = _harness_finalize_candidate(
                        workspace,
                        before=before,
                        dbt_executable=str(getattr(generator, "dbt_executable", "dbt")),
                        materialization_checkpoint=checkpoint,
                        materialization_attempt=attempt,
                        initial_inputs=generator.runtime_metadata.get("initial_dbt_inputs"),
                    )
                    finalization["trigger"] = (
                        "model_step_budget_exhausted"
                        if budget_exhausted
                        else "source_changed_after_materialization" if stale else "agent_exit_without_candidate"
                    )
                    generator.runtime_metadata["harness_finalization"] = finalization
                    if stale and not finalization.get("success"):
                        raise RuntimeError("Latest project edits could not be materialized; refusing a stale DuckDB candidate.")
                if requested.strip().upper().startswith("TASK_UNAVAILABLE"):
                    raise RuntimeError("Agent reported that the task workspace was unavailable.")
                if not changed and not provided:
                    raise RuntimeError(
                        "Agent exited without changing any public project file; "
                        "the original task database cannot be submitted as a delivery."
                    )
                answer = provided or _select_deliverable(workspace, requested, changed)
                if not answer:
                    raise RuntimeError(
                        "Agent changed project files but did not materialize a new DuckDB candidate; "
                        "source edits alone are not a Spider2-DBT submission."
                    )
                target = submission / task_id / answer
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(_safe_relative(workspace, answer), target)
                answer_type = "file"
                record = DbtRunRecord(
                    backend=generator.backend_name, model=generator.model, run_id=run_id, task_id=task_id,
                    elapsed_seconds=time.monotonic() - started, input_tokens=usage["input_tokens"],
                    output_tokens=usage["output_tokens"], cached_input_tokens=usage["cached_input_tokens"],
                    answer_or_path=answer, answer_type=answer_type, changed_files=changed,
                    metadata={
                        **generator.runtime_metadata,
                        "agent_reported_deliverable": requested,
                        "actions": actions,
                    },
                )
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
            message = str(exc)
            error_class = "infra_failure" if _is_infrastructure_failure(message) else "agent_failure"
            failed_usage = generator.runtime_metadata.get("last_usage") or {}
            record = DbtRunRecord(
                backend=generator.backend_name, model=generator.model, run_id=run_id, task_id=task_id,
                elapsed_seconds=time.monotonic() - started,
                input_tokens=int(failed_usage.get("input_tokens") or 0),
                output_tokens=int(failed_usage.get("output_tokens") or 0),
                cached_input_tokens=int(failed_usage.get("cached_input_tokens") or 0),
                changed_files=changed,
                error_class=error_class, error=message,
                metadata=dict(generator.runtime_metadata),
            )
        _append_record(output, record)
        records.append(record)
    return records
