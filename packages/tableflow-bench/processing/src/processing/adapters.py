from __future__ import annotations

import json
import os
import signal
import shutil
import subprocess
import time
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

from openpyxl import load_workbook

from .dataset import RuntimeWorkspace, SpreadsheetBenchTask
from .models import AdapterResult, Usage


INFRA_MARKERS = (
    "429",
    "500 internal server",
    "502",
    "503",
    "504",
    "connection refused",
    "connection reset",
    "connection timed out",
    "context deadline exceeded",
    "insufficient quota",
    "network error",
    "operation timed out",
    "provider query timed out",
    "rate limit",
    "service unavailable",
    "stream disconnected before completion",
    "temporarily unavailable",
    "the operation has timed out",
    "token quota",
    "tool type web_search not supported",
    "validation errors",
    "操作超时",
    "额度已用尽",
)


PROMPT_TEMPLATE = """You are editing a real Excel workbook in an isolated working directory.

Task:
{instruction}

The input is raw/input.xlsx and the required result is output/output.xlsx. The paths are already known; do not list the directory, reread the instruction file, discuss permissions, or only describe a plan.
Minimize model round trips. In the first tool call, run one Python program that loads the workbook and prints a compact but complete inspection of relevant sheets, non-empty cells, formulas, styles, comments, charts, validations, merged ranges, and nearby context. In the next tool call, run one Python program that performs the requested edits and reopens the saved workbook to verify them.
Use openpyxl or other installed spreadsheet tools to perform the requested edit.
Preserve every unrelated sheet, formula, value, chart, style, and workbook property.
Write the final workbook to output/output.xlsx. Do not merely describe the solution.
Before finishing, reopen output/output.xlsx and verify that it is readable and that the requested change is present.
"""


def agent_prompt(task: SpreadsheetBenchTask) -> str:
    return PROMPT_TEMPLATE.format(instruction=task.instruction.strip())


class BackendAdapter(ABC):
    name: str

    def __init__(self, *, model: str, base_url: str, api_key: str, timeout_sec: int) -> None:
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout_sec = timeout_sec

    @abstractmethod
    def run(
        self,
        task: SpreadsheetBenchTask,
        workspace: RuntimeWorkspace,
        trace_dir: Path,
    ) -> AdapterResult:
        raise NotImplementedError


class ClaudeCodeAdapter(BackendAdapter):
    name = "claude_code"

    def __init__(self, *, executable: str | None = None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.executable = executable or _npm_shim("claude.cmd")

    def run(self, task: SpreadsheetBenchTask, workspace: RuntimeWorkspace, trace_dir: Path) -> AdapterResult:
        prompt = agent_prompt(task)
        command = [
            self.executable,
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--model",
            self.model,
            "--effort",
            "medium",
            "--bare",
            "--disable-slash-commands",
            "--setting-sources",
            "",
            "--settings",
            '{"permissions":{"defaultMode":"bypassPermissions"}}',
            "--strict-mcp-config",
            "--mcp-config",
            '{"mcpServers":{}}',
            "--permission-mode",
            "bypassPermissions",
            "--tools",
            "Bash,Read,Write,Edit,Glob,Grep",
            "--no-session-persistence",
            "--dangerously-skip-permissions",
        ]
        env = _base_env()
        env.update(
            {
                "ANTHROPIC_API_KEY": self.api_key,
                "ANTHROPIC_AUTH_TOKEN": self.api_key,
                "ANTHROPIC_BASE_URL": self.base_url,
                "ANTHROPIC_MODEL": self.model,
                "ANTHROPIC_DEFAULT_HAIKU_MODEL": self.model,
                "ANTHROPIC_DEFAULT_SONNET_MODEL": self.model,
                "ANTHROPIC_DEFAULT_OPUS_MODEL": self.model,
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                "CLAUDE_CODE_DISABLE_UNKNOWN_MODEL_WINDOW_ENFORCEMENT": "1",
                "CLAUDE_CODE_MAX_CONTEXT_TOKENS": "131072",
            }
        )
        return _run_cli(
            command,
            cwd=workspace.root,
            env=env,
            output_path=workspace.output_path,
            trace_dir=trace_dir,
            timeout_sec=self.timeout_sec,
            usage_parser=_parse_claude_usage,
            stdin_text=prompt,
        )


class CodexAdapter(BackendAdapter):
    name = "codex"

    def __init__(self, *, executable: str | None = None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.executable = executable or _npm_shim("codex.cmd")

    def run(self, task: SpreadsheetBenchTask, workspace: RuntimeWorkspace, trace_dir: Path) -> AdapterResult:
        prompt = agent_prompt(task)
        responses_base = self.base_url
        if not responses_base.endswith("/v1"):
            responses_base += "/v1"
        model_catalog = Path(__file__).with_name("codex_model_catalog.json").resolve()
        command = [
            self.executable,
            "exec",
            "--disable",
            "multi_agent",
            "--disable",
            "apps",
            "--disable",
            "plugins",
            "--disable",
            "browser_use",
            "--disable",
            "computer_use",
            "--disable",
            "image_generation",
            "--json",
            "--ephemeral",
            "--ignore-user-config",
            "--ignore-rules",
            "--skip-git-repo-check",
            "--dangerously-bypass-approvals-and-sandbox",
            "-C",
            str(workspace.root),
            "-m",
            self.model,
            "-c",
            'model_provider="tableflow_gateway"',
            "-c",
            'model_providers.tableflow_gateway.name="TableFlow Gateway"',
            "-c",
            f'model_providers.tableflow_gateway.base_url="{responses_base}"',
            "-c",
            'model_providers.tableflow_gateway.env_key="TABLEFLOW_BENCH_API_KEY"',
            "-c",
            'model_providers.tableflow_gateway.wire_api="responses"',
            "-c",
            "model_providers.tableflow_gateway.request_max_retries=10",
            "-c",
            "model_providers.tableflow_gateway.stream_max_retries=10",
            "-c",
            f'model_catalog_json="{model_catalog.as_posix()}"',
            "-c",
            "include_apps_instructions=false",
            "-c",
            "include_collaboration_mode_instructions=false",
            "-c",
            "include_permissions_instructions=false",
            "-c",
            "include_environment_context=false",
            "-c",
            'web_search="disabled"',
            "-",
        ]
        env = _base_env()
        env["TABLEFLOW_BENCH_API_KEY"] = self.api_key
        return _run_cli(
            command,
            cwd=workspace.root,
            env=env,
            output_path=workspace.output_path,
            trace_dir=trace_dir,
            timeout_sec=self.timeout_sec,
            usage_parser=_parse_codex_usage,
            stdin_text=prompt,
        )


class OurSDKAdapter(BackendAdapter):
    name = "our"

    def run(self, task: SpreadsheetBenchTask, workspace: RuntimeWorkspace, trace_dir: Path) -> AdapterResult:
        from tableflow.processing.config import ProcessingClaudeSDKConfig
        from tableflow.processing.entry import ProcessingClaudeSDKEntry, ProcessingTask

        run_dir = trace_dir / "sdk_run"
        config = ProcessingClaudeSDKConfig(
            model_name=self.model,
            fallback_model=None,
            analysis_model=self.model,
            fast_model=self.model,
            node_model_routing=False,
            api_key=self.api_key,
            base_url=self.base_url,
            output_root=run_dir,
            max_turns=24,
            subagent_max_turns=10,
            repair_rounds=1,
            execution_timeout_sec=min(self.timeout_sec, 900),
            thinking_enabled=False,
            max_thinking_tokens=0,
            effort="medium",
            script_replay_enabled=False,
            script_replay_library=None,
            script_replay_accept_after_exec=False,
            script_replay_respect_finalizer=True,
            script_replay_only=False,
            public_finalizer_mode="off",
            semantic_acceptance_gate=True,
            explicit_subagent_prepass=True,
            incremental_execution="auto",
            incremental_step_repairs=2,
            incremental_fast_steps=True,
            incremental_fusion=True,
            incremental_max_fused_nodes=3,
        )
        started = time.perf_counter()
        try:
            result = ProcessingClaudeSDKEntry(config).run_task(
                ProcessingTask(
                    task_id=task.opaque_id,
                    task_objective=task.instruction,
                    input_paths=[workspace.input_path],
                    output_dir=run_dir,
                    default_output_name="output.xlsx",
                )
            )
            result_dict = result.to_dict()
            (trace_dir / "sdk_result.json").write_text(
                json.dumps(result_dict, ensure_ascii=False, indent=2, default=str) + "\n",
                encoding="utf-8",
            )
            candidate = _selected_sdk_output(result_dict)
            if candidate is not None:
                shutil.copy2(candidate, workspace.output_path)
            elapsed = time.perf_counter() - started
            usage = _usage_from_mapping(result_dict.get("sdk_usage"))
            if _valid_workbook(workspace.output_path):
                return AdapterResult(
                    status="completed",
                    latency_sec=elapsed,
                    output_path=str(workspace.output_path),
                    usage=usage,
                    metadata={
                        "runtime_accept": bool(result_dict.get("success")),
                        "selected_attempt": result_dict.get("selected_attempt"),
                        "public_finalizer_mode": "off",
                        "script_replay_enabled": False,
                    },
                )
            text = json.dumps(result_dict, ensure_ascii=False, default=str)
            retryable = is_infrastructure_error(text)
            return AdapterResult(
                status="infra_failure" if retryable else "agent_failure",
                latency_sec=elapsed,
                usage=usage,
                error="SDK produced no readable output workbook",
                retryable=retryable,
                metadata={"runtime_accept": bool(result_dict.get("success"))},
            )
        except Exception as exc:
            elapsed = time.perf_counter() - started
            error = f"{type(exc).__name__}: {exc}"
            retryable = is_infrastructure_error(error)
            (trace_dir / "sdk_exception.txt").write_text(error + "\n", encoding="utf-8")
            return AdapterResult(
                status="infra_failure" if retryable else "agent_failure",
                latency_sec=elapsed,
                error=error,
                retryable=retryable,
            )


def make_adapter(
    backend: str,
    *,
    model: str,
    base_url: str,
    api_key: str,
    timeout_sec: int,
) -> BackendAdapter:
    classes = {"our": OurSDKAdapter, "claude_code": ClaudeCodeAdapter, "codex": CodexAdapter}
    try:
        adapter_class = classes[backend]
    except KeyError as exc:
        raise ValueError(f"Unknown backend: {backend}") from exc
    return adapter_class(model=model, base_url=base_url, api_key=api_key, timeout_sec=timeout_sec)


def is_infrastructure_error(text: str) -> bool:
    lowered = str(text or "").lower()
    return any(marker in lowered for marker in INFRA_MARKERS)


def _run_cli(
    command: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    output_path: Path,
    trace_dir: Path,
    timeout_sec: int,
    usage_parser: Any,
    stdin_text: str | None = None,
) -> AdapterResult:
    started = time.perf_counter()
    trace_dir.mkdir(parents=True, exist_ok=True)
    process: subprocess.Popen[str] | None = None
    try:
        popen_kwargs: dict[str, Any] = {}
        if os.name == "nt":
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            popen_kwargs["start_new_session"] = True
        process = subprocess.Popen(
            command,
            cwd=cwd,
            env=env,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            **popen_kwargs,
        )
        stdout, stderr = process.communicate(input=stdin_text, timeout=timeout_sec)
        stdout = stdout or ""
        stderr = stderr or ""
        (trace_dir / "stdout.jsonl").write_text(stdout, encoding="utf-8")
        (trace_dir / "stderr.txt").write_text(stderr, encoding="utf-8")
        elapsed = time.perf_counter() - started
        usage = usage_parser(stdout)
        if _valid_workbook(output_path):
            return AdapterResult(
                status="completed",
                latency_sec=elapsed,
                output_path=str(output_path),
                usage=usage,
                exit_code=process.returncode,
            )
        error = _cli_error(stdout, stderr) or "Agent produced no readable output workbook"
        retryable = is_infrastructure_error(stderr + "\n" + stdout)
        return AdapterResult(
            status="infra_failure" if retryable else "agent_failure",
            latency_sec=elapsed,
            usage=usage,
            error=error,
            retryable=retryable,
            exit_code=process.returncode,
        )
    except subprocess.TimeoutExpired as exc:
        if process is not None:
            _terminate_process_tree(process)
            trailing_stdout, trailing_stderr = process.communicate()
        else:
            trailing_stdout, trailing_stderr = "", ""
        elapsed = time.perf_counter() - started
        stdout = _decode_timeout(exc.stdout) + (trailing_stdout or "")
        stderr = _decode_timeout(exc.stderr) + (trailing_stderr or "")
        (trace_dir / "stdout.jsonl").write_text(stdout, encoding="utf-8")
        (trace_dir / "stderr.txt").write_text(stderr, encoding="utf-8")
        if _valid_workbook(output_path):
            return AdapterResult(
                status="completed",
                latency_sec=elapsed,
                output_path=str(output_path),
                usage=usage_parser(stdout),
                error=f"process timeout after {timeout_sec}s; artifact preserved for official scoring",
                retryable=False,
                metadata={"process_timeout_after_artifact": True},
            )
        return AdapterResult(
            status="infra_failure",
            latency_sec=elapsed,
            usage=usage_parser(stdout),
            error=f"process timeout after {timeout_sec}s",
            retryable=True,
        )
    except OSError as exc:
        return AdapterResult(
            status="infra_failure",
            latency_sec=time.perf_counter() - started,
            error=f"{type(exc).__name__}: {exc}",
            retryable=True,
        )


def _terminate_process_tree(process: subprocess.Popen[str]) -> None:
    """Stop CLI descendants so a timed-out benchmark does not consume worker slots."""
    if process.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(process.pid), "/T", "/F"],
            capture_output=True,
            check=False,
            timeout=30,
        )
    else:
        os.killpg(process.pid, signal.SIGKILL)


def _parse_claude_usage(text: str) -> Usage:
    latest: dict[str, Any] | None = None
    for item in _json_lines(text):
        if isinstance(item.get("usage"), dict):
            latest = item["usage"]
        result = item.get("result")
        if isinstance(result, dict) and isinstance(result.get("usage"), dict):
            latest = result["usage"]
    return _usage_from_mapping(latest)


def _parse_codex_usage(text: str) -> Usage:
    latest: dict[str, Any] | None = None
    for item in _json_lines(text):
        candidates = [item.get("usage")]
        nested = item.get("turn") or item.get("item")
        if isinstance(nested, dict):
            candidates.append(nested.get("usage"))
        for candidate in candidates:
            if isinstance(candidate, dict):
                latest = candidate
    return _usage_from_mapping(latest)


def _usage_from_mapping(value: Any) -> Usage:
    data = value if isinstance(value, dict) else {}
    input_details = data.get("input_tokens_details") if isinstance(data.get("input_tokens_details"), dict) else {}
    return Usage(
        input_tokens=_int(data.get("input_tokens") or data.get("input") or data.get("prompt_tokens")),
        output_tokens=_int(data.get("output_tokens") or data.get("output") or data.get("completion_tokens")),
        cache_read_tokens=_int(
            data.get("cache_read_input_tokens")
            or data.get("cached_input_tokens")
            or input_details.get("cached_tokens")
        ),
        cache_write_tokens=_int(data.get("cache_creation_input_tokens") or data.get("cache_write_input_tokens")),
    )


def _selected_sdk_output(result: dict[str, Any]) -> Path | None:
    attempts = result.get("attempts") if isinstance(result.get("attempts"), list) else []
    selected = result.get("selected_attempt")
    ordered = []
    if isinstance(selected, int):
        ordered.extend(item for item in attempts if item.get("attempt_index") == selected)
    ordered.extend(item for item in reversed(attempts) if item not in ordered)
    for attempt in ordered:
        execution = attempt.get("execution_result") if isinstance(attempt.get("execution_result"), dict) else {}
        for raw in execution.get("output_files") or []:
            path = Path(str(raw))
            if _valid_workbook(path):
                return path
        candidate_dir = attempt.get("candidate_output_dir")
        if candidate_dir:
            for path in Path(str(candidate_dir)).glob("*.xlsx"):
                if _valid_workbook(path):
                    return path
    return None


def _valid_workbook(path: Path) -> bool:
    if not path.is_file() or path.stat().st_size == 0:
        return False
    try:
        workbook = load_workbook(path, read_only=True, data_only=False)
        workbook.close()
        return True
    except Exception:
        return False


def _json_lines(text: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line in text.splitlines():
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            rows.append(value)
    return rows


def _npm_shim(name: str) -> str:
    candidate = Path(os.getenv("APPDATA", "")) / "npm" / name
    if candidate.is_file():
        return str(candidate)
    found = shutil.which(name)
    if found:
        return found
    raise FileNotFoundError(f"CLI executable not found: {name}")


def _base_env() -> dict[str, str]:
    env = dict(os.environ)
    env.pop("CLAUDECODE", None)
    env.pop("CODEX_THREAD_ID", None)
    return env


def _last_error(text: str) -> str | None:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1][-2000:] if lines else None


def _cli_error(stdout: str, stderr: str) -> str | None:
    for item in reversed(_json_lines(stdout)):
        if item.get("type") not in {"error", "turn.failed"}:
            continue
        error = item.get("error")
        if isinstance(error, dict) and error.get("message"):
            return str(error["message"])[-2000:]
        if item.get("message"):
            return str(item["message"])[-2000:]
    return _last_error(stderr or stdout)


def _decode_timeout(value: str | bytes | None) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value or ""


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0
