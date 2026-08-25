from __future__ import annotations

import copy
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any, Callable, Protocol

from openpyxl import load_workbook

from .codex_bridge import CodexResponsesBridge
from .contracts import (
    AdapterOutcome,
    AdapterRequest,
    PROMPT_CONTRACT_VERSION,
    UsageMetrics,
)
from .provider_proxy import ProviderCallProxy


INFRA_MARKERS = (
    "429",
    "502",
    "503",
    "504",
    "connection refused",
    "connection reset",
    "connection timed out",
    "context deadline exceeded",
    "insufficient quota",
    "network error",
    "provider query timed out",
    "rate limit",
    "service unavailable",
    "stream disconnected",
    "temporarily unavailable",
    "timed out",
    "token quota",
    "操作超时",
    "额度已用尽",
)

PROVIDER_FATAL_MARKERS = {
    "quota_exhausted": (
        "quota_exhausted",
        "额度已用尽",
        "insufficient quota",
        "token quota",
        "remainquota",
    ),
    "authentication_failed": (
        "authentication_failed",
        "failed to authenticate",
        "401 unauthorized",
        "access token could not be refreshed",
        "refresh token was already used",
    ),
    "routing_unavailable": (
        "routing_unavailable",
        "no available channel",
        "channel unavailable",
        "可用渠道不存在",
    ),
    "provider_overloaded": (
        "system cpu overloaded",
    ),
}

# Claude Code emits ``<synthetic>`` for locally synthesized stream events.  It
# is an event marker, not the upstream model selected for the request.  Keep
# this normalization in one place so that synthetic metadata cannot turn a
# successful paid task into a false model-mismatch failure.
SYNTHETIC_MODEL_MARKERS = frozenset({"<synthetic>", "synthetic"})

CODEX_NATIVE_PROFILE_MODEL = "gpt-5.5"


class AgentAdapter(Protocol):
    name: str

    def run(self, request: AdapterRequest) -> AdapterOutcome: ...


class OurAdapter:
    name = "our"

    def run(self, request: AdapterRequest) -> AdapterOutcome:
        request.log_dir.mkdir(parents=True, exist_ok=True)
        objective_path = request.log_dir / "module_objective.txt"
        result_path = request.log_dir / "sdk_result.json"
        objective = request.case.instruction
        if not objective.strip():
            return AdapterOutcome(
                status="infra_failure",
                duration_sec=0.0,
                retryable=False,
                error="Module objective must not be empty",
            )
        objective_path.write_text(
            objective,
            encoding="utf-8",
            newline="\n",
        )
        command = [
            sys.executable,
            "-m",
            "tableflow_bench.processing.our_worker",
            "--task-key",
            request.case.opaque_id,
            "--objective-file",
            str(objective_path),
            "--input",
            str(request.workspace.input_path),
            "--output",
            str(request.workspace.output_path),
            "--model",
            request.model,
            "--result-json",
            str(result_path),
        ]
        with ProviderCallProxy(
            request.base_url,
            model_call_limit=request.model_call_limit,
            trace_path=request.log_dir / "provider_calls.jsonl",
        ) as proxy:
            env = _base_env(request.tool_bin)
            env.update(
                {
                    "TABLEFLOW_BENCH_BASE_URL": proxy.base_url,
                    "TABLEFLOW_BENCH_API_KEY": request.api_key,
                    "DF_MODEL": request.model,
                    "DF_PROCESSING_SDK_MODEL": request.model,
                    "DF_PROCESSING_SDK_ANALYSIS_MODEL": request.model,
                    "DF_PROCESSING_SDK_FAST_MODEL": request.model,
                    "DF_PROCESSING_SDK_NODE_MODEL_ROUTING": "0",
                    "DF_PROCESSING_SDK_SCRIPT_REPLAY": "0",
                    "DF_PROCESSING_SDK_PUBLIC_FINALIZER_MODE": "contract_only",
                    "DF_PROCESSING_SDK_THINKING": "1",
                    "DF_PROCESSING_SDK_MAX_THINKING_TOKENS": "4096",
                    "DF_PROCESSING_SDK_EFFORT": "medium",
                    "DF_CLAUDE_SETTING_SOURCES": "none",
                }
            )
            outcome = _run_process(
                agent=self.name,
                command=command,
                request=request,
                env=env,
                stdin_text=None,
                usage_parser=lambda _text: UsageMetrics(),
                abort_check=lambda: (
                    proxy.operational_halt_reason
                    or (
                        f"model_call_limit_reached ({proxy.model_call_limit})"
                        if proxy.call_limit_reached and proxy.in_flight_count == 0
                        else None
                    )
                ),
            )
            transport_usage = proxy.usage
            model_call_count = proxy.model_call_count
            provider_request_attempt_count = proxy.forwarded_attempt_count
            call_limit_reached = proxy.call_limit_reached
        outcome.metadata.update(
            {
                "sdk_task_objective_contract": "public_dataset_instruction_only",
                "sdk_task_objective_source": "PublicTaskCase.instruction",
                "sdk_task_objective_path": str(objective_path),
                "sdk_task_objective_sha256": hashlib.sha256(
                    objective.encode("utf-8")
                ).hexdigest(),
                "cli_prompt_passed_to_sdk": False,
                "oracle_fields_passed_to_generation": False,
            }
        )
        if result_path.is_file():
            try:
                result = json.loads(result_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                result = None
            if isinstance(result, dict):
                outcome.usage = usage_from_mapping(result.get("sdk_usage"))
                outcome.metadata.update(
                    {
                        "runtime_success": result.get("success"),
                        "selected_attempt": result.get("selected_attempt"),
                        "sdk_result": str(result_path),
                    }
                )
                if not outcome.error and result.get("error"):
                    outcome.error = str(result["error"])
                fatal_reason = provider_fatal_reason(
                    json.dumps(result, ensure_ascii=False, default=str)
                )
                if outcome.status != "completed" and fatal_reason:
                    outcome.status = "infra_failure"
                    outcome.retryable = True
                    outcome.error = f"Provider halted: {fatal_reason}"
                elif (
                    outcome.status != "completed"
                    and result.get("success") is False
                    and not str(outcome.error or "").startswith(
                        ("Provider transport halted:", "Timed out after")
                    )
                ):
                    # The SDK completed a full trajectory and made an explicit
                    # capability decision.  Incidental 429/timeout text from an
                    # internally recovered call must not make the whole task
                    # externally retryable.
                    outcome.status = "agent_failure"
                    outcome.retryable = False
        _attach_transport_usage(outcome, transport_usage)
        outcome.metadata["provider_request_attempt_count"] = (
            provider_request_attempt_count
        )
        _apply_model_call_limit(
            outcome,
            count=model_call_count,
            limit=request.model_call_limit,
            reached=call_limit_reached,
        )
        return outcome


class ClaudeCodeAdapter:
    name = "claude_code"

    def __init__(self, executable: str | None = None) -> None:
        self.executable = executable

    def run(self, request: AdapterRequest) -> AdapterOutcome:
        prompt = _require_cli_prompt(request)
        try:
            executable = self.executable or resolve_cli("claude")
        except FileNotFoundError as exc:
            return _unavailable(self.name, exc)
        with ProviderCallProxy(
            request.base_url,
            model_call_limit=request.model_call_limit,
            trace_path=request.log_dir / "provider_calls.jsonl",
        ) as proxy:
            env = build_claude_env(
                api_key=request.api_key,
                base_url=proxy.base_url,
                model=request.model,
                tool_bin=request.tool_bin,
            )
            outcome = _run_process(
                agent=self.name,
                command=build_claude_command(executable, request.model),
                request=request,
                env=env,
                stdin_text=prompt,
                usage_parser=parse_claude_usage,
                abort_check=lambda: (
                    proxy.operational_halt_reason
                    or (
                        f"model_call_limit_reached ({proxy.model_call_limit})"
                        if proxy.call_limit_reached and proxy.in_flight_count == 0
                        else None
                    )
                ),
            )
            transport_usage = proxy.usage
            model_call_count = proxy.model_call_count
            provider_request_attempt_count = proxy.forwarded_attempt_count
            call_limit_reached = proxy.call_limit_reached
        outcome.metadata["transport"] = "local_anthropic_messages_proxy"
        _attach_transport_usage(outcome, transport_usage)
        outcome.metadata["provider_request_attempt_count"] = (
            provider_request_attempt_count
        )
        _apply_model_call_limit(
            outcome,
            count=model_call_count,
            limit=request.model_call_limit,
            reached=call_limit_reached,
        )
        observed_models = _claude_response_models(
            request.log_dir / "stdout.jsonl"
        )
        outcome.metadata["response_models"] = observed_models
        outcome.metadata["model_audit"] = (
            "verified"
            if observed_models == [request.model]
            else "unverifiable_no_provider_model"
            if not observed_models
            else "mismatch"
        )
        if observed_models and observed_models != [request.model]:
            outcome.status = "infra_failure"
            outcome.output_path = None
            outcome.retryable = False
            outcome.error = (
                "Claude Code response model mismatch: requested "
                f"{request.model}, observed {', '.join(observed_models)}"
            )
        return outcome


class CodexAdapter:
    name = "codex"

    def __init__(self, executable: str | None = None) -> None:
        self.executable = executable

    def run(self, request: AdapterRequest) -> AdapterOutcome:
        prompt = _require_cli_prompt(request)
        try:
            executable = self.executable or resolve_cli("codex")
            request.log_dir.mkdir(parents=True, exist_ok=True)
            catalog_path = request.log_dir / "codex_model_catalog.json"
            catalog_metadata = _write_codex_catalog(
                catalog_path,
                model=request.model,
                context_window=request.context_window,
            )
        except (FileNotFoundError, OSError, RuntimeError) as exc:
            return _unavailable(self.name, exc)
        codex_home = request.log_dir / "codex_home"
        codex_home.mkdir(parents=True, exist_ok=True)
        env = _base_env(request.tool_bin)
        env["CODEX_HOME"] = str(codex_home.resolve())
        env["TABLEFLOW_BENCH_API_KEY"] = request.api_key
        with CodexResponsesBridge(
            request.base_url,
            trace_path=request.log_dir / "codex_bridge_requests.jsonl",
            model_call_limit=request.model_call_limit,
        ) as bridge:
            outcome = _run_process(
                agent=self.name,
                command=build_codex_command(
                    executable,
                    request=request,
                    catalog_path=catalog_path,
                    provider_base_url=bridge.base_url,
                ),
                request=request,
                env=env,
                stdin_text=prompt,
                usage_parser=parse_codex_usage,
                abort_check=lambda: (
                    bridge.operational_halt_reason
                    or (
                        f"model_call_limit_reached ({bridge.model_call_limit})"
                        if bridge.call_limit_reached and bridge.in_flight_count == 0
                        else None
                    )
                ),
            )
            raw_observed_models = bridge.observed_models
            observed_models = [
                model
                for model in raw_observed_models
                if not is_synthetic_model_marker(model)
            ]
            transport_usage = bridge.usage
            model_call_count = bridge.model_call_count
            provider_request_attempt_count = bridge.forwarded_attempt_count
            call_limit_reached = bridge.call_limit_reached
        outcome.metadata["transport"] = "local_responses_to_chat_bridge"
        outcome.metadata["codex_home_isolated"] = True
        outcome.metadata["codex_native_profile"] = catalog_metadata
        _attach_transport_usage(outcome, transport_usage)
        outcome.metadata["provider_request_attempt_count"] = (
            provider_request_attempt_count
        )
        _apply_model_call_limit(
            outcome,
            count=model_call_count,
            limit=request.model_call_limit,
            reached=call_limit_reached,
        )
        outcome.metadata["response_models"] = observed_models
        ignored_models = sorted(set(raw_observed_models) - set(observed_models))
        if ignored_models:
            outcome.metadata["ignored_response_models"] = ignored_models
        outcome.metadata["model_audit"] = (
            "verified"
            if observed_models == [request.model]
            else "unverifiable_no_provider_model"
            if not observed_models
            else "mismatch"
        )
        if observed_models and observed_models != [request.model]:
            outcome.status = "infra_failure"
            outcome.output_path = None
            outcome.retryable = False
            outcome.error = (
                "Codex upstream response model mismatch: requested "
                f"{request.model}, observed {', '.join(observed_models)}"
            )
        return outcome


def make_adapter(name: str) -> AgentAdapter:
    adapters: dict[str, type[OurAdapter] | type[ClaudeCodeAdapter] | type[CodexAdapter]] = {
        "our": OurAdapter,
        "claude_code": ClaudeCodeAdapter,
        "codex": CodexAdapter,
    }
    try:
        return adapters[name]()
    except KeyError as exc:
        raise ValueError(f"Unknown backend: {name}") from exc


def _require_cli_prompt(request: AdapterRequest) -> str:
    if request.prompt is None:
        raise ValueError("CLI adapters require the official instance prompt")
    return request.prompt


def build_claude_command(executable: str, model: str) -> list[str]:
    return [
        executable,
        "-p",
        "--bare",
        "--safe-mode",
        "--setting-sources",
        "",
        "--strict-mcp-config",
        "--disable-slash-commands",
        "--no-session-persistence",
        "--permission-mode",
        "bypassPermissions",
        "--model",
        model,
        "--effort",
        "medium",
        "--output-format",
        "stream-json",
        "--verbose",
    ]


def build_claude_env(
    *,
    api_key: str,
    base_url: str,
    model: str,
    tool_bin: Path | None = None,
) -> dict[str, str]:
    env = _base_env(tool_bin)
    env.update(
        {
            "ANTHROPIC_API_KEY": api_key,
            "ANTHROPIC_AUTH_TOKEN": api_key,
            "ANTHROPIC_BASE_URL": base_url.rstrip("/"),
            "ANTHROPIC_MODEL": model,
            "ANTHROPIC_DEFAULT_HAIKU_MODEL": model,
            "ANTHROPIC_DEFAULT_SONNET_MODEL": model,
            "ANTHROPIC_DEFAULT_OPUS_MODEL": model,
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "CLAUDE_CODE_DISABLE_UNKNOWN_MODEL_WINDOW_ENFORCEMENT": "1",
        }
    )
    return env


def build_codex_command(
    executable: str,
    *,
    request: AdapterRequest,
    catalog_path: Path,
    provider_base_url: str | None = None,
) -> list[str]:
    api_base = (provider_base_url or request.base_url).rstrip("/")
    if not api_base.endswith("/v1"):
        api_base += "/v1"
    return [
        executable,
        "exec",
        "--json",
        "--ephemeral",
        "--ignore-user-config",
        "--ignore-rules",
        "--skip-git-repo-check",
        "--dangerously-bypass-approvals-and-sandbox",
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
        "-C",
        str(request.workspace.root),
        "-m",
        request.model,
        "-c",
        'model_provider="tableflow_gateway"',
        "-c",
        'model_providers.tableflow_gateway.name="TableFlow Evaluation Gateway"',
        "-c",
        f'model_providers.tableflow_gateway.base_url="{api_base}"',
        "-c",
        'model_providers.tableflow_gateway.env_key="TABLEFLOW_BENCH_API_KEY"',
        "-c",
        'model_providers.tableflow_gateway.wire_api="responses"',
        "-c",
        f'model_catalog_json="{catalog_path.as_posix()}"',
        "-c",
        "project_doc_max_bytes=0",
        "-c",
        'web_search="disabled"',
        "-",
    ]


def resolve_cli(name: str) -> str:
    candidates = [f"{name}.cmd", f"{name}.exe", name] if os.name == "nt" else [name]
    for candidate in candidates:
        found = shutil.which(candidate)
        if found:
            return found
    raise FileNotFoundError(f"CLI executable not found: {name}")


def is_infrastructure_error(text: str) -> bool:
    lowered = str(text or "").lower()
    return any(marker in lowered for marker in INFRA_MARKERS)


def provider_fatal_reason(text: str) -> str | None:
    lowered = str(text or "").lower()
    for reason, markers in PROVIDER_FATAL_MARKERS.items():
        if any(marker in lowered for marker in markers):
            return reason
    return None


def parse_claude_usage(text: str) -> UsageMetrics:
    latest: dict[str, Any] | None = None
    cost: float | None = None
    for event in _json_lines(text):
        if isinstance(event.get("usage"), dict):
            latest = event["usage"]
        if event.get("total_cost_usd") is not None:
            cost = _float_or_none(event.get("total_cost_usd"))
    usage = usage_from_mapping(latest)
    usage.reported_cost_usd = cost
    return usage


def parse_codex_usage(text: str) -> UsageMetrics:
    latest: dict[str, Any] | None = None
    for event in _json_lines(text):
        candidates = [event.get("usage")]
        nested = event.get("turn") or event.get("item")
        if isinstance(nested, dict):
            candidates.append(nested.get("usage"))
        for candidate in candidates:
            if isinstance(candidate, dict):
                latest = candidate
    return usage_from_mapping(latest)


def _claude_response_models(path: Path) -> list[str]:
    if not path.is_file():
        return []
    return parse_claude_response_models(
        path.read_text(encoding="utf-8", errors="replace")
    )


def parse_claude_response_models(text: str) -> list[str]:
    observed: set[str] = set()
    for event in _json_lines(text):
        message = event.get("message")
        if not isinstance(message, dict):
            continue
        model = message.get("model")
        if isinstance(model, str) and model and not is_synthetic_model_marker(model):
            observed.add(model)
    return sorted(observed)


def is_synthetic_model_marker(value: object) -> bool:
    """Return whether a CLI/API model field is synthetic event metadata."""

    return (
        isinstance(value, str)
        and value.strip().casefold() in SYNTHETIC_MODEL_MARKERS
    )


def usage_from_mapping(value: Any) -> UsageMetrics:
    data = value if isinstance(value, dict) else {}
    input_details = (
        data.get("input_tokens_details")
        if isinstance(data.get("input_tokens_details"), dict)
        else {}
    )
    return UsageMetrics(
        input_tokens=_int(
            data.get("input_tokens") or data.get("input") or data.get("prompt_tokens")
        ),
        output_tokens=_int(
            data.get("output_tokens") or data.get("output") or data.get("completion_tokens")
        ),
        cache_read_tokens=_int(
            data.get("cache_read_input_tokens")
            or data.get("cached_input_tokens")
            or input_details.get("cached_tokens")
        ),
        cache_write_tokens=_int(
            data.get("cache_creation_input_tokens")
            or data.get("cache_write_input_tokens")
        ),
        reported_cost_usd=_float_or_none(
            data.get("total_cost_usd") or data.get("cost_usd")
        ),
    )


def _run_process(
    *,
    agent: str,
    command: list[str],
    request: AdapterRequest,
    env: dict[str, str],
    stdin_text: str | None,
    usage_parser: Any,
    abort_check: Callable[[], str | None] | None = None,
) -> AdapterOutcome:
    request.log_dir.mkdir(parents=True, exist_ok=True)
    stdout_path = request.log_dir / "stdout.jsonl"
    stderr_path = request.log_dir / "stderr.log"
    invocation_path = request.log_dir / "invocation.json"
    invocation_path.write_text(
        json.dumps(
            {
                "agent": agent,
                "command": command,
                "cwd": str(request.workspace.root),
                "model": request.model,
                "prompt_contract": PROMPT_CONTRACT_VERSION,
                "model_call_limit": request.model_call_limit,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    started = time.perf_counter()
    process: subprocess.Popen[str] | None = None
    try:
        stdin_path: Path | None = None
        if stdin_text is not None:
            stdin_path = request.log_dir / "stdin.txt"
            stdin_path.write_text(stdin_text, encoding="utf-8", newline="\n")
        process_kwargs: dict[str, Any] = {}
        if os.name == "nt":
            process_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            process_kwargs["start_new_session"] = True
        timed_out = False
        operational_halt: str | None = None
        stdin_handle = stdin_path.open("rb") if stdin_path is not None else None
        try:
            with stdout_path.open("wb") as stdout_handle, stderr_path.open(
                "wb"
            ) as stderr_handle:
                process = subprocess.Popen(
                    command,
                    cwd=request.workspace.root,
                    env=env,
                    stdin=stdin_handle or subprocess.DEVNULL,
                    stdout=stdout_handle,
                    stderr=stderr_handle,
                    **process_kwargs,
                )
                deadline = time.monotonic() + request.timeout_sec
                while process.poll() is None:
                    if abort_check is not None:
                        operational_halt = abort_check()
                        if operational_halt:
                            _terminate_process_tree(process)
                            break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        timed_out = True
                        _terminate_process_tree(process)
                        break
                    try:
                        process.wait(timeout=min(0.25, remaining))
                    except subprocess.TimeoutExpired:
                        continue
        finally:
            if stdin_handle is not None:
                stdin_handle.close()
        stdout = stdout_path.read_text(encoding="utf-8", errors="replace")
        stderr = stderr_path.read_text(encoding="utf-8", errors="replace")
        duration = time.perf_counter() - started
        usage = usage_parser(stdout)
        fatal_reason = provider_fatal_reason(stdout + "\n" + stderr)
        if operational_halt:
            if _readable_workbook(request.workspace.output_path):
                return AdapterOutcome(
                    status="completed",
                    duration_sec=duration,
                    output_path=str(request.workspace.output_path),
                    usage=usage,
                    return_code=process.returncode if process is not None else None,
                    error=(
                        "Provider transport halted after producing a workbook: "
                        f"{operational_halt}"
                    ),
                    metadata={"artifact_before_provider_transport_halt": True},
                )
            return AdapterOutcome(
                status="infra_failure",
                duration_sec=duration,
                usage=usage,
                return_code=process.returncode if process is not None else None,
                retryable=True,
                error=f"Provider transport halted: {operational_halt}",
            )
        if timed_out:
            if _readable_workbook(request.workspace.output_path):
                return AdapterOutcome(
                    status="completed",
                    duration_sec=duration,
                    output_path=str(request.workspace.output_path),
                    usage=usage,
                    return_code=process.returncode if process is not None else None,
                    error=f"Timed out after {request.timeout_sec}s after producing a workbook",
                    metadata={"artifact_before_timeout": True},
                )
            return AdapterOutcome(
                status="infra_failure",
                duration_sec=duration,
                usage=usage,
                return_code=process.returncode if process is not None else None,
                retryable=True,
                error=f"Timed out after {request.timeout_sec}s",
            )
        if _readable_workbook(request.workspace.output_path):
            metadata: dict[str, Any] = {
                "prompt_contract": PROMPT_CONTRACT_VERSION
            }
            error: str | None = None
            if fatal_reason:
                metadata["provider_halt_reason"] = fatal_reason
                metadata["artifact_before_provider_halt"] = True
                error = f"Provider halted after producing a workbook: {fatal_reason}"
            return AdapterOutcome(
                status="completed",
                duration_sec=duration,
                output_path=str(request.workspace.output_path),
                usage=usage,
                return_code=process.returncode,
                error=error,
                metadata=metadata,
            )
        error = _extract_error(stdout, stderr) or "Agent produced no readable workbook"
        retryable = is_infrastructure_error(stdout + "\n" + stderr)
        return AdapterOutcome(
            status="infra_failure" if retryable else "agent_failure",
            duration_sec=duration,
            usage=usage,
            return_code=process.returncode,
            retryable=retryable,
            error=error,
            metadata={"prompt_contract": PROMPT_CONTRACT_VERSION},
        )
    except OSError as exc:
        stderr_path.write_text(f"{type(exc).__name__}: {exc}\n", encoding="utf-8")
        return AdapterOutcome(
            status="infra_failure",
            duration_sec=time.perf_counter() - started,
            retryable=False,
            error=f"{type(exc).__name__}: {exc}",
        )


def _attach_transport_usage(
    outcome: AdapterOutcome, transport_usage: UsageMetrics
) -> None:
    outcome.metadata["transport_usage"] = asdict(transport_usage)
    recorded = outcome.usage
    outcome.metadata["transport_usage_matches_recorded"] = (
        recorded.input_tokens == transport_usage.input_tokens
        and recorded.output_tokens == transport_usage.output_tokens
        and recorded.cache_read_tokens == transport_usage.cache_read_tokens
        and recorded.cache_write_tokens == transport_usage.cache_write_tokens
    )
    if _usage_token_total(recorded) == 0 and _usage_token_total(transport_usage) > 0:
        outcome.usage = transport_usage
        outcome.metadata["usage_source"] = "transport_proxy_fallback"
    else:
        outcome.metadata["usage_source"] = "agent_final_aggregate"


def _apply_model_call_limit(
    outcome: AdapterOutcome,
    *,
    count: int,
    limit: int,
    reached: bool,
) -> None:
    outcome.metadata.update(
        {
            "model_call_count": count,
            "model_call_limit": limit,
            "model_call_limit_reached": reached,
        }
    )
    if not reached or provider_fatal_reason(outcome.error or ""):
        return
    message = f"Benchmark model call limit reached ({limit})"
    if outcome.status == "completed":
        outcome.metadata["artifact_before_call_limit"] = True
        outcome.error = f"{message} after producing a workbook"
        return
    outcome.status = "agent_failure"
    outcome.retryable = False
    outcome.output_path = None
    outcome.error = message


def _usage_token_total(usage: UsageMetrics) -> int:
    return (
        usage.input_tokens
        + usage.output_tokens
        + usage.cache_read_tokens
        + usage.cache_write_tokens
    )


def _write_codex_catalog(
    path: Path,
    *,
    model: str,
    context_window: int,
) -> dict[str, Any]:
    source_path, source_catalog = _load_codex_model_catalog()
    source_profile = next(
        (
            item
            for item in source_catalog.get("models", [])
            if isinstance(item, dict)
            and item.get("slug") == CODEX_NATIVE_PROFILE_MODEL
        ),
        None,
    )
    if source_profile is None:
        raise RuntimeError(
            f"Codex native profile {CODEX_NATIVE_PROFILE_MODEL!r} is missing from "
            f"{source_path}"
        )
    template = (source_profile.get("model_messages") or {}).get(
        "instructions_template"
    )
    if not isinstance(template, str) or not template.strip():
        raise RuntimeError(
            f"Codex native profile {CODEX_NATIVE_PROFILE_MODEL!r} has no official "
            f"instructions template in {source_path}"
        )

    profile = copy.deepcopy(source_profile)
    profile["slug"] = model
    profile["display_name"] = model
    profile["context_window"] = context_window
    profile["max_context_window"] = context_window
    payload = {"models": [profile]}
    serialized = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    path.write_text(serialized, encoding="utf-8")
    return {
        "source_model": CODEX_NATIVE_PROFILE_MODEL,
        "evaluation_model": model,
        "source_catalog_client_version": source_catalog.get("client_version"),
        "source_catalog_etag": source_catalog.get("etag"),
        "instructions_template_sha256": hashlib.sha256(
            template.encode("utf-8")
        ).hexdigest(),
        "task_catalog_sha256": hashlib.sha256(serialized.encode("utf-8")).hexdigest(),
    }


def _load_codex_model_catalog() -> tuple[Path, dict[str, Any]]:
    candidates: list[Path] = []
    explicit = os.getenv("TABLEFLOW_BENCH_CODEX_MODEL_CATALOG")
    if explicit:
        candidates.append(Path(explicit).expanduser())
    codex_home = os.getenv("CODEX_HOME")
    if codex_home:
        candidates.append(Path(codex_home).expanduser() / "models_cache.json")
    candidates.append(Path.home() / ".codex" / "models_cache.json")

    for candidate in candidates:
        if not candidate.is_file():
            continue
        try:
            value = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"Cannot read Codex model catalog {candidate}: {exc}") from exc
        if isinstance(value, dict):
            return candidate.resolve(), value
        raise RuntimeError(f"Codex model catalog is not a JSON object: {candidate}")
    checked = ", ".join(str(path) for path in candidates)
    raise RuntimeError(
        "Codex official model catalog was not found. Run the installed Codex CLI once "
        "to populate models_cache.json or set TABLEFLOW_BENCH_CODEX_MODEL_CATALOG. "
        f"Checked: {checked}"
    )


def _base_env(tool_bin: Path | None = None) -> dict[str, str]:
    env = dict(os.environ)
    for inherited_runtime_key in (
        "CLAUDECODE",
        "CODEX_INTERNAL_ORIGINATOR_OVERRIDE",
        "CODEX_PERMISSION_PROFILE",
        "CODEX_SANDBOX_NETWORK_DISABLED",
        "CODEX_SESSION_ID",
        "CODEX_THREAD_ID",
    ):
        env.pop(inherited_runtime_key, None)
    env["PYTHONIOENCODING"] = "utf-8"
    path_parts = [str(Path(sys.executable).resolve().parent)]
    if tool_bin is not None:
        path_parts.insert(0, str(tool_bin.resolve()))
    path_parts.append(env.get("PATH", ""))
    env["PATH"] = os.pathsep.join(path_parts)
    return env


def _unavailable(agent: str, exc: Exception) -> AdapterOutcome:
    return AdapterOutcome(
        status="infra_failure",
        duration_sec=0.0,
        retryable=False,
        error=f"{agent} unavailable: {type(exc).__name__}: {exc}",
    )


def _readable_workbook(path: Path) -> bool:
    if not path.is_file() or path.stat().st_size == 0:
        return False
    try:
        workbook = load_workbook(path, read_only=True, data_only=False)
        workbook.close()
        return True
    except Exception:
        return False


def _terminate_process_tree(process: subprocess.Popen[str]) -> None:
    if process.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                capture_output=True,
                check=False,
                timeout=15,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:
            pass
    if process.poll() is None:
        try:
            process.kill()
        except OSError:
            pass
    try:
        process.wait(timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        pass


def _extract_error(stdout: str, stderr: str) -> str | None:
    for event in reversed(_json_lines(stdout)):
        error = event.get("error")
        if isinstance(error, dict) and error.get("message"):
            return str(error["message"])[-2000:]
        if event.get("is_error") and event.get("result"):
            return str(event["result"])[-2000:]
        if event.get("type") in {"error", "turn.failed"} and event.get("message"):
            return str(event["message"])[-2000:]
    lines = [line.strip() for line in (stderr or stdout).splitlines() if line.strip()]
    return lines[-1][-2000:] if lines else None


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


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _float_or_none(value: Any) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None
