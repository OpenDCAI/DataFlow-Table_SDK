from __future__ import annotations

import copy
import csv
import hashlib
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any, Callable, Protocol

from openpyxl import load_workbook

from .claude_chat_bridge import ClaudeChatCompletionsBridge
from .codex_bridge import CodexResponsesBridge
from .contracts import (
    AdapterOutcome,
    AdapterRequest,
    UsageMetrics,
)
from .provider_proxy import (
    ProviderCallProxy,
    TokenCostBudget,
    native_messages_policy_for_model,
)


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


def _accounting_drain_seconds(request: AdapterRequest) -> float:
    """Read a bounded, non-semantic accounting wait from task-local env."""

    raw = request.runtime_env.get("TABLEFLOW_BENCH_ACCOUNTING_DRAIN_SECONDS", "5")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        value = 5.0
    return max(0.0, min(30.0, value))

# Claude Code emits ``<synthetic>`` for locally synthesized stream events.  It
# is an event marker, not the upstream model selected for the request.  Keep
# this normalization in one place so that synthetic metadata cannot turn a
# successful paid task into a false model-mismatch failure.
SYNTHETIC_MODEL_MARKERS = frozenset({"<synthetic>", "synthetic"})

CODEX_NATIVE_PROFILE_MODEL = "gpt-5.5"

_API_PROFILE_ENV = "TABLEFLOW_BENCH_API_PROFILE"
_CHAT_NO_REASONING_PROFILE = "chat_no_explicit_reasoning"


def _api_profile(request: AdapterRequest) -> str | None:
    """Return an explicit benchmark transport profile, never a model guess."""

    value = request.runtime_env.get(
        _API_PROFILE_ENV,
        os.getenv(_API_PROFILE_ENV, ""),
    ).strip().casefold()
    if not value:
        return None
    if value != _CHAT_NO_REASONING_PROFILE:
        raise ValueError(
            f"{_API_PROFILE_ENV} must be {_CHAT_NO_REASONING_PROFILE} when set"
        )
    return value


def _profiled_extra_body(
    extra_body: dict[str, Any] | None,
    profile: str | None,
) -> dict[str, Any] | None:
    """Omit explicit reasoning requests without changing other provider options."""

    if profile != _CHAT_NO_REASONING_PROFILE:
        return copy.deepcopy(extra_body) if extra_body else None
    value = copy.deepcopy(extra_body or {})
    for key in ("thinking", "reasoning", "reasoning_effort"):
        value.pop(key, None)
    include = value.get("include")
    if isinstance(include, list):
        kept = [
            item
            for item in include
            if not str(item).casefold().startswith("reasoning.")
        ]
        if kept:
            value["include"] = kept
        else:
            value.pop("include", None)
    template = value.get("chat_template_kwargs")
    if isinstance(template, dict):
        for key in ("thinking", "reasoning", "reasoning_effort"):
            template.pop(key, None)
        if not template:
            value.pop("chat_template_kwargs", None)
    return value or None


def _profiled_our_runtime_env(
    runtime_env: dict[str, str],
    profile: str | None,
) -> dict[str, str]:
    value = dict(runtime_env)
    if profile == _CHAT_NO_REASONING_PROFILE:
        # Keep the same SWE controller, tools, prompts, execution owner and
        # validation contract.  Only the upstream wire representation changes.
        value.update(
            {
                "DF_PROCESSING_SWE_PROVIDER_PROTOCOL": "openai_chat",
                "DF_PROCESSING_SDK_CHAT_REASONING_EFFORT": "",
            }
        )
    return value


class AgentAdapter(Protocol):
    name: str

    def run(self, request: AdapterRequest) -> AdapterOutcome: ...


class OurAdapter:
    name = "our"

    def run(self, request: AdapterRequest) -> AdapterOutcome:
        try:
            api_profile = _api_profile(request)
        except ValueError as exc:
            return AdapterOutcome(
                status="infra_failure",
                duration_sec=0.0,
                retryable=False,
                error=str(exc),
                metadata={"model_call_count": 0, "provider_request_attempt_count": 0},
            )
        runtime_env = _profiled_our_runtime_env(request.runtime_env, api_profile)
        provider_extra_body = _profiled_extra_body(
            request.provider_extra_body,
            api_profile,
        )
        request.log_dir.mkdir(parents=True, exist_ok=True)
        objective_path = request.log_dir / "module_objective.txt"
        result_path = request.log_dir / "sdk_result.json"
        objective = (
            request.module_objective
            if request.module_objective is not None
            else request.case.instruction
        )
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
        recovery = _recover_prior_committed_checkpoint(request)
        if recovery is not None:
            return AdapterOutcome(
                status="completed",
                duration_sec=float(recovery["duration_sec"]),
                output_path=str(request.workspace.output_path),
                return_code=0,
                retryable=False,
                metadata={
                    "sdk_task_objective_contract": request.module_objective_contract,
                    "sdk_task_objective_source": (
                        "AdapterRequest.module_objective"
                        if request.module_objective is not None
                        else "PublicTaskCase.instruction"
                    ),
                    "sdk_task_objective_path": str(objective_path),
                    "sdk_task_objective_sha256": hashlib.sha256(
                        objective.encode("utf-8")
                    ).hexdigest(),
                    "cli_prompt_passed_to_sdk": False,
                    "oracle_fields_passed_to_generation": False,
                    "runtime_success": True,
                    "selected_attempt": None,
                    "model_call_count": 0,
                    "provider_request_attempt_count": 0,
                    "committed_checkpoint_recovery": recovery,
                },
            )
        if os.getenv(
            "TABLEFLOW_BENCH_COMMITTED_RECOVERY_REQUIRED", "0"
        ).strip().casefold() in {"1", "true", "yes", "on"}:
            return AdapterOutcome(
                status="infra_failure",
                duration_sec=0.0,
                retryable=True,
                error=(
                    "Committed-checkpoint recovery was required, but no eligible "
                    "prior checkpoint was found; no provider request was started"
                ),
                metadata={
                    "model_call_count": 0,
                    "provider_request_attempt_count": 0,
                    "committed_checkpoint_recovery_required": True,
                },
            )
        command = [
            sys.executable,
            str(Path(__file__).with_name("our_worker.py")),
            "--task-key",
            request.case.opaque_id,
            "--objective-file",
            str(objective_path),
            "--output",
            str(request.workspace.output_path),
            "--model",
            request.model,
            "--result-json",
            str(result_path),
            "--artifact-kind",
            request.artifact_kind,
        ]
        # SheetCopilot deliberately exposes a narrow AdapterTaskCase without
        # benchmark-category metadata.  Only add the chart requirement when a
        # richer caller actually supplies that optional field.
        if str(getattr(request.case, "category", "")).casefold() == "visualization":
            command.extend(("--required-chart-count", "1"))
        resume_session_id = runtime_env.get(
            "TABLEFLOW_BENCH_RESUME_SESSION_ID", ""
        ).strip()
        resume_private_runtime = runtime_env.get(
            "TABLEFLOW_BENCH_RESUME_PRIVATE_RUNTIME_ROOT", ""
        ).strip()
        if resume_session_id or resume_private_runtime:
            return AdapterOutcome(
                status="infra_failure", duration_sec=0.0, retryable=False,
                error="resume_checkpoint_unavailable: session ID alone does not restore budgets or pending tools; no provider request started",
                metadata={"operational_status": "awaiting_diagnosis", "last_execution_stage": "resume_admission",
                          "model_call_count": 0, "provider_request_attempt_count": 0},
            )
        for input_path in request.workspace.generation_inputs:
            command.extend(("--input", str(input_path)))
        effort = runtime_env.get(
            "DF_PROCESSING_SDK_CHAT_REASONING_EFFORT", os.getenv("DF_PROCESSING_SDK_CHAT_REASONING_EFFORT", "medium")
        ).strip() or "medium"
        cache_ttl = runtime_env.get(
            "TABLEFLOW_BENCH_PROMPT_CACHE_TTL", "5m"
        ).strip() or "5m"
        sdk_protocol = runtime_env.get(
            "DF_PROCESSING_SWE_PROVIDER_PROTOCOL", os.getenv("DF_PROCESSING_SWE_PROVIDER_PROTOCOL", "anthropic_messages")
        ).strip() or "anthropic_messages"
        if sdk_protocol not in {"anthropic_messages", "openai_chat", "openai_responses"}:
            return AdapterOutcome(
                status="infra_failure", duration_sec=0.0, retryable=False,
                error="Unsupported explicit SDK provider protocol; no provider request started",
                metadata={"model_call_count": 0, "provider_request_attempt_count": 0},
            )
        # Select transport policy from the explicit caller protocol, not the
        # model name. A Chat caller must not inherit Anthropic-only fields or
        # the native /messages endpoint requirement. Native callers retain it.
        native_messages_policy = (
            native_messages_policy_for_model(request.model, effort=effort, cache_ttl=cache_ttl)
            if sdk_protocol == "anthropic_messages" else None
        )
        adapter_started_monotonic = time.perf_counter()
        budget_json = request.runtime_env.get('TABLEFLOW_BENCH_TOKEN_COST_BUDGET', '')
        cost_budget = TokenCostBudget(**json.loads(budget_json)) if budget_json else None
        with ProviderCallProxy(
            request.base_url,
            model_call_limit=request.model_call_limit,
            trace_path=request.log_dir / "provider_calls.jsonl",
            upstream_extra_body=provider_extra_body,
            native_messages_policy=native_messages_policy,
            cost_budget=cost_budget,
        ) as proxy:
            env = _base_env(request.tool_bin)
            env.update(
                {
                    "TABLEFLOW_BENCH_BASE_URL": proxy.base_url,
                    "TABLEFLOW_BENCH_API_KEY": request.api_key,
                    "DF_MODEL": request.model,
                    "DF_PROCESSING_SDK_CHAT_REASONING_EFFORT": "medium",
                }
            )
            env.update(runtime_env)
            env["TABLEFLOW_BENCH_MODEL_CALL_LIMIT"] = str(request.model_call_limit)
            env["TABLEFLOW_BENCH_CONTEXT_WINDOW"] = str(request.context_window)
            # The agent subprocess talks to the per-task ProviderCallProxy on
            # loopback.  The proxy itself may need an inherited corporate or
            # desktop proxy to reach the external gateway, but routing the
            # subprocess's 127.0.0.1 hop through that proxy can stall every
            # task until its wall-clock guard fires.  Apply the bypass only to
            # the child environment; ProviderCallProxy keeps the parent's
            # upstream proxy configuration.
            _ensure_loopback_proxy_bypass(env)
            if provider_extra_body:
                env["CLAUDE_CODE_EXTRA_BODY"] = json.dumps(
                    provider_extra_body,
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
            execution_started_monotonic = time.perf_counter()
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
            # Cost admission uses a non-retryable HTTP 400, not process-tree
            # termination: no provider request in flight does not prove that
            # all local tools have finished. Let SDK error handling unwind.
            execution_window = (
                execution_started_monotonic,
                execution_started_monotonic + max(0.0, float(outcome.duration_sec)),
            )
            accounting_drained = proxy.wait_for_drain(
                _accounting_drain_seconds(request)
            )
            accounting = proxy.accounting_snapshot(execution_window)
            accounting_pending_call_indices = [
                int(item["call_index"])
                for item in accounting.get("pending_calls") or []
            ]
            transport_usage = usage_from_mapping(accounting.get("usage"))
            model_call_count = int(accounting.get("model_call_count") or 0)
            provider_request_attempt_count = int(
                accounting.get("forwarded_attempt_count") or 0
            )
            call_limit_reached = bool(accounting.get("call_limit_reached"))
            token_cost_budget = accounting.get('token_cost_budget')
            observed_models = list(accounting.get("observed_models") or [])
            request_policy = proxy.request_policy
            cache_health = proxy.cache_health
            provider_timing = accounting["timing"]
        outcome.metadata.update(
            {
                "api_profile": api_profile or "default",
                "explicit_reasoning_request": (
                    False if api_profile == _CHAT_NO_REASONING_PROFILE else None
                ),
                "sdk_task_objective_contract": request.module_objective_contract,
                "sdk_task_objective_source": (
                    "AdapterRequest.module_objective"
                    if request.module_objective is not None
                    else "PublicTaskCase.instruction"
                ),
                "sdk_task_objective_path": str(objective_path),
                "sdk_task_objective_sha256": hashlib.sha256(
                    objective.encode("utf-8")
                ).hexdigest(),
                "cli_prompt_passed_to_sdk": False,
                "oracle_fields_passed_to_generation": False,
                "accounting_barrier": {
                    "drained": bool(accounting_drained),
                    "pending": not bool(accounting_drained),
                    "pending_request_ids": accounting_pending_call_indices,
                    "reserved_request_count": int(
                        accounting.get("reserved_request_count") or 0
                    ),
                    "scope": "reserved_and_forwarded_provider_requests",
                },
            }
        )
        if result_path.is_file():
            try:
                result = json.loads(result_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                result = None
            if isinstance(result, dict):
                outcome.usage = usage_from_mapping(result.get("sdk_usage"))
                delivery = _runtime_delivery_facts(result, request)
                outcome.metadata.update(
                    {
                        "runtime_success": result.get("success"),
                        "selected_attempt": result.get("selected_attempt"),
                        "sdk_result": str(result_path),
                        **delivery,
                    }
                )
                if not outcome.error and result.get("error"):
                    outcome.error = str(result["error"])
                fatal_reason = provider_fatal_reason(json.dumps(result, ensure_ascii=False, default=str))
                # A readable output is evidence, not delivery.  The SDK must
                # explicitly publish/confirm a candidate before the adapter
                # reports completion.  This prevents a parameter error, call
                # limit, or partial runtime exit after a write from silently
                # converting an artifact into a successful benchmark result.
                if (
                    outcome.status == "completed"
                    and not delivery["explicit_submission"]
                    and not delivery.get("recovered_submission")
                ):
                    if fatal_reason or is_infrastructure_error(
                        str(outcome.error or "")
                    ):
                        outcome.status = "infra_failure"
                        outcome.retryable = True
                    else:
                        outcome.status = "agent_failure"
                        outcome.retryable = False
                    if delivery["artifact_available"]:
                        outcome.metadata["artifact_before_runtime_failure"] = (
                            str(request.workspace.output_path)
                        )
                    outcome.output_path = None
                    if not outcome.error:
                        outcome.error = (
                            "Runtime produced an artifact without explicit "
                            "model submission evidence"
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
                recovery_facts = _runtime_recovery_facts(result)
                outcome.metadata['candidate_attempt_evidence'] = _candidate_attempt_evidence(result)
                if recovery_facts:
                    outcome.metadata.update(recovery_facts)
                    if (
                        outcome.status != "completed"
                        and recovery_facts["operational_status"]
                        in {"awaiting_recovery", "awaiting_diagnosis", "harness_failure"}
                    ):
                        # Pausing is deliberate: the benchmark runner's retry
                        # unit is a whole task, not the interrupted workbook
                        # operation.  Marking this retryable would silently ask
                        # the model to solve the task again.
                        outcome.status = "infra_failure"
                        outcome.retryable = False
        _attach_transport_usage(outcome, transport_usage)
        outcome.metadata["provider_request_attempt_count"] = (
            provider_request_attempt_count
        )
        outcome.metadata["response_models"] = observed_models
        outcome.metadata["provider_protocol"] = (
            "openai_responses_native" if sdk_protocol == "openai_responses" else
            "openai_chat_direct" if sdk_protocol == "openai_chat" else "anthropic_messages_native"
            if request_policy is not None
            else "provider_passthrough"
        )
        outcome.metadata["provider_request_policy"] = request_policy
        outcome.metadata["provider_cache_health"] = cache_health
        _attach_timing(
            outcome,
            provider_timing,
            request.log_dir,
            adapter_window=execution_window,
        )
        model_matches = provider_model_names_match(request.model, observed_models)
        outcome.metadata["model_audit"] = (
            "verified"
            if model_matches
            else "unverifiable_no_provider_model"
            if not observed_models
            else "mismatch"
        )
        if observed_models and not model_matches:
            outcome.status = "infra_failure"
            outcome.output_path = None
            outcome.retryable = False
            outcome.error = (
                "Our SDK response model mismatch: requested "
                f"{request.model}, observed {', '.join(observed_models)}"
            )
        _apply_model_call_limit(
            outcome,
            count=model_call_count,
            limit=request.model_call_limit,
            reached=call_limit_reached,
        )
        _apply_token_cost_stop(outcome, token_cost_budget)
        _enforce_our_recovery_boundary(outcome)
        return outcome


def _apply_token_cost_stop(outcome: AdapterOutcome, budget: dict[str, Any] | None) -> None:
    if budget is None:
        return
    outcome.metadata['token_cost_budget'] = budget
    reason = budget.get('stop_reason')
    if not reason or outcome.status == 'completed':
        return
    unknown = reason == 'token_cost_accounting_incomplete'
    outcome.status = 'infra_failure' if unknown else 'agent_failure'
    outcome.retryable = False
    outcome.metadata.update(operational_status='awaiting_diagnosis' if unknown else 'resource_limit',
                            last_execution_stage='provider_admission', last_execution_code=reason,
                            dispatch_decision='pause_diagnosis' if unknown else 'stop_resource_limit',
                            failure_origin='unknown' if unknown else 'none')
    outcome.error = f"{reason}: {budget['estimated_spend']:.6f}/{budget['limit']:.6f} {budget['unit']}"


def _selected_attempt_record(result: dict[str, Any]) -> dict[str, Any] | None:
    """Bind nested evidence to an explicit attempt index, never the first file."""
    selected = result.get("selected_attempt")
    attempts = result.get("attempts")
    if type(selected) is not int or not isinstance(attempts, list):
        return None
    matching = [item for item in attempts if isinstance(item, dict)
                and type(item.get("attempt_index")) is int and item["attempt_index"] == selected]
    return matching[0] if len(matching) == 1 else None


def _candidate_attempt_evidence(result: dict[str, Any]) -> dict[str, Any]:
    """Audit rejected private candidates separately from accepted delivery."""
    report = result.get('candidate_probe_report')
    if report is None:
        # Public SDK success serializes probe evidence inside its attempt.
        # Failed runs have no selected attempt; the last *indexed* attempt's
        # session report is useful audit evidence, never submission authority.
        selected = _selected_attempt_record(result)
        attempts = result.get("attempts")
        indexed = [item for item in attempts if isinstance(item, dict)
                   and type(item.get("attempt_index")) is int] if isinstance(attempts, list) else []
        latest_items = [item for item in indexed
                        if item["attempt_index"] == max(entry["attempt_index"] for entry in indexed)]
        latest = latest_items[0] if len(latest_items) == 1 else None
        source = selected if selected is not None else latest
        report = source.get("candidate_probe_report") if source is not None else {}
    if not isinstance(report, dict):
        return {}
    candidates = [c for c in report.get('candidates', []) if isinstance(c, dict)]
    return {'execution_count': report.get('execution_count'),
            'remaining_executions': report.get('remaining_executions'),
            'terminal_intents': report.get('terminal_intents', []),
            'candidates': [{'candidate_id': c.get('candidate_id'),
                            'artifact_usable': c.get('artifact_usable'),
                            'factual_blockers': c.get('factual_blockers', []),
                            'objective_failure_facts': c.get('objective_failure_facts', []),
                            'artifact_recovery': c.get('artifact_recovery', {})} for c in candidates]}


def _enforce_our_recovery_boundary(outcome: AdapterOutcome) -> None:
    """A task retry is not a provider-request or submission recovery.

    Preserve interrupted trajectories for adjudication, rather than buy a new
    answer after a dispatched request. This does not change SDK in-session
    recovery or the other backends' delivery contracts.
    """
    if (outcome.status == "completed" and outcome.metadata.get("explicit_submission") is not True
            and not (outcome.metadata.get('native_submission_evidence') or {}).get('recovered_or_automatically_submitted')):
        if outcome.output_path:
            outcome.metadata["artifact_before_runtime_failure"] = outcome.output_path
        outcome.status = "infra_failure"
        outcome.output_path = None
        outcome.retryable = False
        outcome.metadata.update(operational_status="awaiting_diagnosis",
                                completion_status="submission_evidence_missing")
        outcome.error = outcome.error or "SDK result missing or invalid; readable artifact alone is not submission evidence"
    if (outcome.status == "infra_failure" and outcome.retryable
            and int(outcome.metadata.get("provider_request_attempt_count") or 0) > 0):
        outcome.retryable = False
        outcome.metadata.setdefault("operational_status", "awaiting_recovery")
        outcome.metadata["whole_task_replay_blocked"] = "provider_request_already_dispatched; resume/adjudicate saved trajectory"


class ClaudeCodeAdapter:
    name = "claude_code"

    def __init__(self, executable: str | None = None) -> None:
        self.executable = executable

    def run(self, request: AdapterRequest) -> AdapterOutcome:
        prompt = _require_cli_prompt(request)
        try:
            api_profile = _api_profile(request)
        except ValueError as exc:
            return AdapterOutcome(
                status="infra_failure", duration_sec=0.0, retryable=False,
                error=str(exc),
                metadata={"model_call_count": 0, "provider_request_attempt_count": 0},
            )
        provider_extra_body = _profiled_extra_body(
            request.provider_extra_body,
            api_profile,
        )
        try:
            executable = self.executable or resolve_cli("claude")
        except FileNotFoundError as exc:
            return _unavailable(self.name, exc)
        use_chat_bridge = (
            api_profile == _CHAT_NO_REASONING_PROFILE
            or _claude_code_requires_chat_bridge(request.model)
        )
        observed_models: list[str]
        adapter_started_monotonic = time.perf_counter()
        with ProviderCallProxy(
            request.base_url,
            model_call_limit=request.model_call_limit,
            trace_path=request.log_dir / "provider_calls.jsonl",
            upstream_extra_body=(
                provider_extra_body if use_chat_bridge else None
            ),
        ) as proxy:
            if use_chat_bridge:
                with ClaudeChatCompletionsBridge(
                    proxy.base_url,
                    api_key=request.api_key,
                    model=request.model,
                    trace_path=request.log_dir / "claude_chat_bridge.jsonl",
                ) as bridge:
                    execution_started_monotonic = time.perf_counter()
                    outcome = _run_claude_code(
                        executable=executable,
                        request=request,
                        prompt=prompt,
                        provider_proxy=proxy,
                        base_url=bridge.base_url,
                        extra_body=None,
                    )
                    observed_models = bridge.observed_models
                transport = "local_anthropic_messages_to_chat_bridge"
            else:
                execution_started_monotonic = time.perf_counter()
                outcome = _run_claude_code(
                    executable=executable,
                    request=request,
                    prompt=prompt,
                    provider_proxy=proxy,
                    base_url=proxy.base_url,
                    extra_body=provider_extra_body,
                )
                observed_models = _claude_response_models(
                    request.log_dir / "stdout.jsonl"
                )
                transport = "local_anthropic_messages_proxy"
            execution_window = (
                execution_started_monotonic,
                execution_started_monotonic + max(0.0, float(outcome.duration_sec)),
            )
            accounting_drained = proxy.wait_for_drain(
                _accounting_drain_seconds(request)
            )
            accounting = proxy.accounting_snapshot(execution_window)
            accounting_pending_call_indices = [
                int(item["call_index"])
                for item in accounting.get("pending_calls") or []
            ]
            transport_usage = usage_from_mapping(accounting.get("usage"))
            model_call_count = int(accounting.get("model_call_count") or 0)
            provider_request_attempt_count = int(
                accounting.get("forwarded_attempt_count") or 0
            )
            call_limit_reached = bool(accounting.get("call_limit_reached"))
            provider_timing = accounting["timing"]
        outcome.metadata["transport"] = transport
        outcome.metadata["api_profile"] = api_profile or "default"
        outcome.metadata["explicit_reasoning_request"] = (
            False if api_profile == _CHAT_NO_REASONING_PROFILE else None
        )
        outcome.metadata["accounting_barrier"] = {
            "drained": bool(accounting_drained),
            "pending": not bool(accounting_drained),
            "pending_request_ids": accounting_pending_call_indices,
            "reserved_request_count": int(
                accounting.get("reserved_request_count") or 0
            ),
            "scope": "reserved_and_forwarded_provider_requests",
        }
        _attach_timing(
            outcome,
            provider_timing,
            request.log_dir,
            adapter_window=execution_window,
        )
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
        model_matches = provider_model_names_match(
            request.model,
            observed_models,
        )
        outcome.metadata["model_audit"] = (
            "verified"
            if model_matches
            else "unverifiable_no_provider_model"
            if not observed_models
            else "mismatch"
        )
        if observed_models and not model_matches:
            outcome.status = "infra_failure"
            outcome.output_path = None
            outcome.retryable = False
            outcome.error = (
                "Claude Code response model mismatch: requested "
                f"{request.model}, observed {', '.join(observed_models)}"
            )
        return outcome


def _run_claude_code(
    *,
    executable: str,
    request: AdapterRequest,
    prompt: str,
    provider_proxy: ProviderCallProxy,
    base_url: str,
    extra_body: dict[str, Any] | None,
) -> AdapterOutcome:
    env = build_claude_env(
        api_key=request.api_key,
        base_url=base_url,
        model=request.model,
        tool_bin=request.tool_bin,
        extra_body=extra_body,
    )
    return _run_process(
        agent="claude_code",
        command=build_claude_command(executable, request.model),
        request=request,
        env=env,
        stdin_text=prompt,
        usage_parser=parse_claude_usage,
        abort_check=lambda: (
            provider_proxy.operational_halt_reason
            or (
                f"model_call_limit_reached ({provider_proxy.model_call_limit})"
                if provider_proxy.call_limit_reached
                and provider_proxy.in_flight_count == 0
                else None
            )
        ),
    )


def _claude_code_requires_chat_bridge(model: str) -> bool:
    return not model.strip().casefold().startswith("claude")


class CodexAdapter:
    name = "codex"

    def __init__(self, executable: str | None = None) -> None:
        self.executable = executable

    def run(self, request: AdapterRequest) -> AdapterOutcome:
        prompt = _require_cli_prompt(request)
        try:
            api_profile = _api_profile(request)
        except ValueError as exc:
            return AdapterOutcome(
                status="infra_failure", duration_sec=0.0, retryable=False,
                error=str(exc),
                metadata={"model_call_count": 0, "provider_request_attempt_count": 0},
            )
        provider_extra_body = _profiled_extra_body(
            request.provider_extra_body,
            api_profile,
        )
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
        adapter_started_monotonic = time.perf_counter()
        with CodexResponsesBridge(
            request.base_url,
            trace_path=request.log_dir / "codex_bridge_requests.jsonl",
            model_call_limit=request.model_call_limit,
            upstream_extra_body=provider_extra_body,
        ) as bridge:
            execution_started_monotonic = time.perf_counter()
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
            execution_window = (
                execution_started_monotonic,
                execution_started_monotonic + max(0.0, float(outcome.duration_sec)),
            )
            accounting_drained = bridge.wait_for_drain(
                _accounting_drain_seconds(request)
            )
            accounting = bridge.accounting_snapshot(execution_window)
            accounting_pending_call_indices = [
                int(item["call_index"])
                for item in accounting.get("pending_calls") or []
            ]
            raw_observed_models = list(accounting.get("observed_models") or [])
            observed_models = [
                model
                for model in raw_observed_models
                if not is_synthetic_model_marker(model)
            ]
            transport_usage = usage_from_mapping(accounting.get("usage"))
            model_call_count = int(accounting.get("model_call_count") or 0)
            provider_request_attempt_count = int(
                accounting.get("forwarded_attempt_count") or 0
            )
            call_limit_reached = bool(accounting.get("call_limit_reached"))
            provider_timing = accounting["timing"]
        outcome.metadata["transport"] = "local_responses_to_chat_bridge"
        outcome.metadata["api_profile"] = api_profile or "default"
        outcome.metadata["explicit_reasoning_request"] = (
            False if api_profile == _CHAT_NO_REASONING_PROFILE else None
        )
        outcome.metadata["accounting_barrier"] = {
            "drained": bool(accounting_drained),
            "pending": not bool(accounting_drained),
            "pending_request_ids": accounting_pending_call_indices,
            "reserved_request_count": int(
                accounting.get("reserved_request_count") or 0
            ),
            "scope": "reserved_and_forwarded_provider_requests",
        }
        _attach_timing(
            outcome,
            provider_timing,
            request.log_dir,
            adapter_window=execution_window,
        )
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
        model_matches = provider_model_names_match(
            request.model,
            observed_models,
        )
        outcome.metadata["model_audit"] = (
            "verified"
            if model_matches
            else "unverifiable_no_provider_model"
            if not observed_models
            else "mismatch"
        )
        if observed_models and not model_matches:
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


def provider_model_names_match(
    requested: str,
    observed: list[str],
) -> bool:
    """Accept provider capitalization while still rejecting another model."""

    normalized = requested.strip().casefold()
    return bool(observed) and all(
        value.strip().casefold() == normalized for value in observed
    )


def _require_cli_prompt(request: AdapterRequest) -> str:
    if request.prompt is None:
        raise ValueError("CLI adapters require the official instance prompt")
    if os.name != "nt" or request.tool_bin is None:
        return request.prompt
    return _WINDOWS_CLI_ENVIRONMENT + "\n\n" + request.prompt


_WINDOWS_CLI_ENVIRONMENT = """<benchmark_runtime_environment version="windows-cli-v1">
The task below is the released benchmark instruction; its shell examples use
Bash syntax. Here you use your agent's normal shell tool. `view_xlsx`, `python3`
and `submit` are installed shell commands on PATH, NOT separate API/MCP tools.
Do not search for tool definitions or implementations. Execute these commands
in the current task workspace, where input/ and output/ already exist.

Match syntax to the actual shell: PowerShell cannot run Bash heredocs, and
Bash cannot run PowerShell cmdlets. For multiline Python, create a .py file
using your normal file-editing tool and run `python3 script.py` in either shell.
If using a Bash heredoc, select Bash explicitly with non-login mode (login=false).
Examples valid in both shells: `view_xlsx input/workbook.xlsx list` (substitute
the input filename below), `python3 script.py`, then `submit` as a separate call.

Solve from the supplied instruction and input workbook. Verification means
checking your own output against that instruction, NOT looking for reference
answers, benchmark datasets, evaluators, other runs, or other task workspaces.
If an environment command fails, report its exact error; do not search outside
this task for solutions. No task information is hidden outside the workspace.
</benchmark_runtime_environment>"""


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
    extra_body: dict[str, Any] | None = None,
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
    if extra_body:
        env["CLAUDE_CODE_EXTRA_BODY"] = json.dumps(
            extra_body,
            ensure_ascii=False,
            separators=(",", ":"),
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
        "allow_login_shell=false",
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
    return any(
        any(marker in message.lower() for marker in INFRA_MARKERS)
        for message in _provider_error_messages(text)
    )


def _provider_error_messages(text: str) -> list[str]:
    """Read provider envelopes, never search scripts/tool output for status codes.

    Plain standalone transport errors are retained for old CLI versions. The
    narrow prefix is necessary: a ValueError mentioning 4429 is not HTTP 429.
    """
    value = str(text or "").strip()
    if not value:
        return []
    try:
        parsed = json.loads(value)
    except (ValueError, TypeError):
        if "\n" in value:
            # JSONL events are safe to parse separately; arbitrary multiline
            # Python tracebacks and embedded code are not transport messages.
            return [message for line in value.splitlines() if line.lstrip().startswith("{")
                    for message in _provider_error_messages(line)]
        if re.match(
            r"^(?:API Error:|HTTP(?:Error)?\s+[45]\d\d|(?:401|429|502|503|504)\s|"
            r"Provider (?:halted|transport|query|request)|transient provider error|"
            r"(?:quota_exhausted|authentication_failed|routing_unavailable)\b|"
            r"(?:insufficient quota|token quota|no available channel|channel unavailable|"
            r"system cpu overloaded|connection refused|connection reset|connection timed out|"
            r"rate limit|service unavailable|stream disconnected|temporarily unavailable)|"
            r"令牌额度已用尽|额度已用尽|分组\s+\S+\s+下模型的可用渠道不存在)",
            value, re.IGNORECASE,
        ):
            return [value]
        return []
    if not isinstance(parsed, dict):
        return []
    messages = []
    # Explicit provider/CLI error events. Tool-result errors are deliberately
    # excluded: their contents describe generated programs, not the provider.
    if parsed.get("type") == "error":
        error = parsed.get("error", parsed.get("message", ""))
        if isinstance(error, dict):
            error = error.get("message", "")
        messages.append(str(error))
    message = parsed.get("message")
    if isinstance(message, dict) and message.get("model") == "<synthetic>":
        for block in message.get("content") or []:
            if isinstance(block, dict) and block.get("type", "text") == "text":
                # Synthetic assistant messages originate in the CLI, not the
                # model. Preserve their transport diagnostics verbatim.
                messages.append(str(block.get("text", "")))
    if parsed.get("type") == "result" and parsed.get("is_error") is True:
        for error in parsed.get("errors") or []:
            messages.extend(_provider_error_messages(str(error)))
    if parsed.get("success") is False:
        messages.extend(_provider_error_messages(str(parsed.get("error") or "")))
        for event in parsed.get("request_events") or []:
            if isinstance(event, dict) and event.get("action") == "terminated":
                messages.extend(_provider_error_messages(str(event.get("error") or "")))
        # Historical SDK transport placeholders used only payload_summary;
        # accept an entire standalone error, never a substring in a script.
        for attempt in parsed.get("attempts") or []:
            if isinstance(attempt, dict):
                messages.extend(_provider_error_messages(str(attempt.get("payload_summary") or "")))
    return messages


def provider_fatal_reason(text: str) -> str | None:
    for message in _provider_error_messages(text):
        lowered = message.lower()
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
    def first(*keys: str, fallback: Any = None) -> Any:
        # An internal accounting snapshot is already normalized. Explicit zero
        # is authoritative, not a reason to fall through to a provider alias.
        return next((data[key] for key in keys if data.get(key) is not None), fallback)

    input_details = (
        data.get("input_tokens_details")
        if isinstance(data.get("input_tokens_details"), dict)
        else {}
    )
    return UsageMetrics(
        input_tokens=_int(
            first("input_tokens", "input", "prompt_tokens")
        ),
        output_tokens=_int(
            first("output_tokens", "output", "completion_tokens")
        ),
        cache_read_tokens=_int(
            first("cache_read_tokens", "cache_read_input_tokens", "cached_input_tokens",
                  fallback=input_details.get("cached_tokens"))
        ),
        cache_write_tokens=_int(
            first("cache_write_tokens", "cache_creation_input_tokens", "cache_write_input_tokens")
        ),
        reported_cost_usd=_float_or_none(
            first("reported_cost_usd", "total_cost_usd", "cost_usd")
        ),
        reported_credit_usage=_float_or_none(first("reported_credit_usage", "credit_usage")),
        reported_credit_unit=(
            str(first("reported_credit_unit", "credit_unit"))
            if first("reported_credit_unit", "credit_unit") is not None
            else None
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
    # Attempt-local telemetry must override inherited task paths. Both SDK
    # native workers and CLI helper processes inherit this exact directory.
    env = {**env, "DF_PROCESSING_RUNTIME_TIMING_DIR": str((request.log_dir / "runtime-timing").resolve())}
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
                "prompt_contract": request.prompt_contract,
                "model_call_limit": request.model_call_limit,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    started = time.perf_counter()
    # The process owner starts one clock before spawning. The same-host child
    # receives that monotonic deadline; SDK startup must not reset its budget.
    deadline = time.monotonic() + request.timeout_sec
    env = dict(env)
    if agent == "our":
        env["TABLEFLOW_BENCH_TASK_TIMEOUT_SEC"] = str(request.timeout_sec)
        env["TABLEFLOW_BENCH_TASK_DEADLINE_MONOTONIC"] = str(deadline)
    process: subprocess.Popen[str] | None = None
    try:
        stdin_path: Path | None = None
        if stdin_text is not None:
            stdin_path = request.log_dir / "stdin.txt"
            stdin_path.write_text(stdin_text, encoding="utf-8", newline="\n")
        process_kwargs: dict[str, Any] = {}
        if os.name == "nt":
            process_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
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
            if _readable_artifact(request.workspace.output_path, request.artifact_kind):
                return AdapterOutcome(
                    status="completed",
                    duration_sec=duration,
                    output_path=str(request.workspace.output_path),
                    usage=usage,
                    return_code=process.returncode if process is not None else None,
                    error=(
                        "Provider transport halted after producing an artifact: "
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
            if _readable_artifact(request.workspace.output_path, request.artifact_kind):
                return AdapterOutcome(
                    status="completed",
                    duration_sec=duration,
                    output_path=str(request.workspace.output_path),
                    usage=usage,
                    return_code=process.returncode if process is not None else None,
                    error=f"Timed out after {request.timeout_sec}s after producing an artifact",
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
        if _readable_artifact(request.workspace.output_path, request.artifact_kind):
            metadata: dict[str, Any] = {
                "prompt_contract": request.prompt_contract
            }
            error: str | None = None
            if fatal_reason:
                metadata["provider_halt_reason"] = fatal_reason
                metadata["artifact_before_provider_halt"] = True
                error = f"Provider halted after producing an artifact: {fatal_reason}"
            return AdapterOutcome(
                status="completed",
                duration_sec=duration,
                output_path=str(request.workspace.output_path),
                usage=usage,
                return_code=process.returncode,
                error=error,
                metadata=metadata,
            )
        error = _extract_error(stdout, stderr) or "Agent produced no readable artifact"
        retryable = is_infrastructure_error(stdout + "\n" + stderr)
        return AdapterOutcome(
            status="infra_failure" if retryable else "agent_failure",
            duration_sec=duration,
            usage=usage,
            return_code=process.returncode,
            retryable=retryable,
            error=error,
            metadata={"prompt_contract": request.prompt_contract},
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
    matches = (
        recorded.input_tokens == transport_usage.input_tokens
        and recorded.output_tokens == transport_usage.output_tokens
        and recorded.cache_read_tokens == transport_usage.cache_read_tokens
        and recorded.cache_write_tokens == transport_usage.cache_write_tokens
    )
    outcome.metadata["transport_usage_matches_recorded"] = matches
    if _usage_token_total(transport_usage) > 0:
        if not matches and _usage_token_total(recorded) > 0:
            outcome.metadata["agent_final_usage"] = asdict(recorded)
        outcome.usage = transport_usage
        outcome.metadata["usage_source"] = "transport_proxy"
    else:
        outcome.metadata["usage_source"] = "agent_final_aggregate"


def _attach_timing(
    outcome: AdapterOutcome,
    provider_timing: dict[str, Any],
    log_dir: Path | None = None,
    adapter_window: tuple[float, float] | None = None,
) -> None:
    """Attach the same transport-boundary timing contract to every backend."""
    adapter_seconds = max(0.0, float(outcome.duration_sec))
    cumulative_seconds = max(
        0.0, float(provider_timing.get("provider_wait_seconds") or 0.0)
    )
    wall_seconds = max(
        0.0, float(provider_timing.get("provider_wait_wall_seconds") or 0.0)
    )
    runtime_timing = _read_runtime_timing(log_dir) if log_dir is not None else {}
    window_seconds: float | None = None
    if adapter_window is not None:
        window_start, window_end = adapter_window
        if window_end >= window_start:
            window_seconds = max(0.0, window_end - window_start)
    # Missing/legacy snapshots are not evidence that timing is complete.  A
    # caller must explicitly provide ``provider_timing_complete=True`` and,
    # when a run window is supplied, the snapshot must confirm that window.
    timing_complete = (
        (provider_timing.get("provider_timing_complete") is True
         or provider_timing.get("provider_window_timing_complete") is True)
        and (adapter_window is None or window_seconds is not None)
        and (
            adapter_window is None
            or provider_timing.get("provider_window_known") is True
        )
    )
    # When a declared execution window is available, use that same window as
    # the numerator's time basis.  ``adapter_wall_seconds`` includes the
    # public outcome duration only; it must not silently absorb the later
    # accounting-drain/context-close period.
    residual_basis_seconds = (
        window_seconds if window_seconds is not None else adapter_seconds
    )
    residual = max(0.0, residual_basis_seconds - wall_seconds)
    timing_unknown_reason = provider_timing.get(
        "provider_timing_unknown_reason"
    )
    if timing_complete:
        timing_unknown_reason = None
    if not timing_complete and not timing_unknown_reason:
        timing_unknown_reason = "timing_snapshot_missing_or_incomplete"
    outcome.metadata["timing"] = {
        "schema_version": "tableflow.adapter-timing.v2",
        "adapter_wall_seconds": round(adapter_seconds, 6),
        "adapter_window_seconds": (
            round(window_seconds, 6) if window_seconds is not None else None
        ),
        # Cumulative time is useful for billing and call diagnostics.  The
        # interval union is the only request time used for wall-clock residue.
        "provider_wait_seconds": round(cumulative_seconds, 6),
        "provider_wait_wall_seconds": round(wall_seconds, 6),
        "adapter_non_request_seconds": (
            round(residual, 6) if timing_complete else None
        ),
        # Compatibility alias for existing consumers; new reports must use the
        # explicitly named adapter_non_request_seconds field.
        "agent_local_seconds": round(residual, 6) if timing_complete else None,
        "provider_request_interval_count": int(
            provider_timing.get("provider_request_interval_count") or 0
        ),
        "provider_request_interval_clipped_count": int(
            provider_timing.get("provider_request_interval_clipped_count") or 0
        ),
        "provider_window_known": (
            provider_timing.get("provider_window_known") is True
        ),
        "provider_in_flight_count": int(
            provider_timing.get("provider_in_flight_count") or 0
        ),
        "provider_timing_missing_interval_count": int(
            provider_timing.get("provider_timing_missing_interval_count") or 0
        ),
        "provider_timing_complete": timing_complete,
        "provider_full_intervals_inside_window": provider_timing.get("provider_timing_complete"),
        "provider_timing_unknown_reason": timing_unknown_reason,
        "provider_boundary_note": provider_timing.get(
            "provider_boundary_note", "unspecified"
        ),
        "excel_queue_seconds": runtime_timing.get("excel_queue_seconds"),
        "excel_reservation_held_seconds": runtime_timing.get("excel_reservation_held_seconds"),
        "excel_call_seconds_by_stage": runtime_timing.get("excel_call_seconds_by_stage"),
        "candidate_check_seconds_by_stage": runtime_timing.get('candidate_check_seconds_by_stage'),
        "candidate_check_timing_note": 'inclusive wall time; nested stages must not be added together or subtracted again from local time',
        "excel_call_timing_note": "instrumented COM call wall time including explicit COM busy retries; not CPU time; missing stages are not zero",
        "runtime_timing_file_count": runtime_timing.get("file_count", 0),
        "runtime_timing_parse_error_count": runtime_timing.get("parse_error_count", 0),
        "provider_wait_measurement": (
            "window_clipped_request_interval_union_for_wall_time; "
            "cumulative_wall_time_for_billing"
        ),
        "adapter_non_request_measurement": (
            "declared_execution_window_minus_window_clipped_provider_request_interval_union; "
            "null_when_timing_incomplete"
        ),
        "includes_workspace_staging": False,
        "includes_batch_queue": False,
        "includes_official_scoring": False,
    }


def _read_runtime_timing(log_dir: Path) -> dict[str, Any]:
    """Read optional local runtime contention telemetry without affecting runs."""
    root = log_dir / "runtime-timing"
    # Older launchers wrote the same schema under host-timing. Read one
    # stream only, preferring canonical telemetry when both are present.
    if not any(root.glob("*.jsonl")):
        legacy = log_dir / "host-timing"
        if any(legacy.glob("*.jsonl")):
            root = legacy
    if not root.is_dir():
        return {"excel_queue_seconds": None, "file_count": 0, "parse_error_count": 0}
    queue_seconds = 0.0
    held_seconds = 0.0
    reservation_seen = False
    file_count = 0
    parse_errors = 0
    call_seconds: dict[str, float] = {}
    candidate_seconds: dict[str, float] = {}
    for path in sorted(root.glob("*.jsonl")):
        file_count += 1
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            parse_errors += 1
            continue
        for line in lines:
            try:
                event = json.loads(line)
            except (TypeError, ValueError):
                parse_errors += 1
                continue
            if isinstance(event, dict) and event.get("event") == "excel_reservation":
                try:
                    queue_seconds += max(0.0, float(event.get("queue_seconds") or 0.0))
                    held_seconds += max(0.0, float(event.get("held_seconds") or 0.0))
                    reservation_seen = True
                except (TypeError, ValueError):
                    parse_errors += 1
            elif isinstance(event, dict) and event.get("event") == "excel_call":
                try:
                    stage = str(event.get("stage") or "unknown")
                    call_seconds[stage] = call_seconds.get(stage, 0.0) + max(0.0, float(event["seconds"]))
                except (KeyError, TypeError, ValueError):
                    parse_errors += 1
            elif isinstance(event, dict) and event.get('event') == 'candidate_check':
                try:
                    stage = str(event['stage'])
                    seconds = float(event['seconds'])
                    if not math.isfinite(seconds) or seconds < 0:
                        raise ValueError('Invalid timing')
                    candidate_seconds[stage] = candidate_seconds.get(stage, 0.0) + seconds
                except (KeyError, TypeError, ValueError):
                    parse_errors += 1
    return {
        "excel_queue_seconds": round(queue_seconds, 6) if reservation_seen else None,
        "excel_reservation_held_seconds": round(held_seconds, 6) if reservation_seen else None,
        "excel_call_seconds_by_stage": {key: round(value, 6) for key, value in call_seconds.items()} or None,
        "candidate_check_seconds_by_stage": {key: round(value, 6) for key, value in candidate_seconds.items()} or None,
        "file_count": file_count,
        "parse_error_count": parse_errors,
    }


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
    if os.name == "nt":
        git = shutil.which("git.exe")
        if git:
            bash_bin = Path(git).parent.parent / "bin"
            if (bash_bin / "bash.exe").is_file():
                path_parts.append(str(bash_bin))
    if tool_bin is not None:
        path_parts.insert(0, str(tool_bin.resolve()))
        bootstrap = tool_bin / "bash_env.sh"
        if bootstrap.is_file():
            env["BASH_ENV"] = str(bootstrap.resolve())
    path_parts.extend(env.get("PATH", "").split(os.pathsep))
    seen, unique = set(), []
    for item in path_parts:
        item = item.strip().strip('"')
        if not item:
            continue
        identity = os.path.normcase(os.path.normpath(item)).casefold() if os.name == "nt" else os.path.normpath(item)
        if identity not in seen:
            unique.append(item)
            seen.add(identity)
    env["PATH"] = os.pathsep.join(unique)
    return env


def _ensure_loopback_proxy_bypass(env: dict[str, str]) -> None:
    """Make local adapter bridges immune to inherited outbound proxies."""

    required = ("127.0.0.1", "localhost", "::1")
    inherited: list[str] = []
    for key in ("NO_PROXY", "no_proxy"):
        inherited.extend(
            item.strip()
            for item in str(env.get(key) or "").split(",")
            if item.strip()
        )
    merged = list(dict.fromkeys([*inherited, *required]))
    value = ",".join(merged)
    # Python requests and the Claude CLI do not have identical case handling
    # on every platform, so publish both conventional spellings.
    env["NO_PROXY"] = value
    env["no_proxy"] = value


def _unavailable(agent: str, exc: Exception) -> AdapterOutcome:
    return AdapterOutcome(
        status="infra_failure",
        duration_sec=0.0,
        retryable=False,
        error=f"{agent} unavailable: {type(exc).__name__}: {exc}",
    )


def _runtime_delivery_facts(
    result: dict[str, Any], request: AdapterRequest
) -> dict[str, Any]:
    """Extract delivery evidence without judging business correctness.

    ``success`` is an SDK/runtime outcome, while a readable file is merely an
    artifact fact.  Keeping these facts separate prevents a partially written
    workbook (or a call-limit fallback) from being reported as a completed
    benchmark task.  The fallback for older payloads is intentionally narrow:
    a successful run with a selected attempt is accepted only when no
    completion action was emitted at all.
    """

    artifact_available = _readable_artifact(
        request.workspace.output_path, request.artifact_kind
    )
    completion_action = result.get("completion_action")
    completion_action = completion_action if isinstance(completion_action, dict) else {}
    publication = result.get("candidate_publication")
    publication = publication if isinstance(publication, dict) else {}
    runtime_success = result.get("success") is True
    native = None
    if isinstance(result.get('task_outcome'), dict):
        try:
            from tableflow.processing.entry import verify_submission_delivery
            native = verify_submission_delivery(result, request.workspace.output_path)
        except ImportError:
            pass
    recovered_submission = bool(native and native.get('recovered_or_automatically_submitted'))
    model_confirmed = result.get("model_confirmed_submission") is True
    action_kind = str(completion_action.get("kind") or "")
    action_origin = str(completion_action.get("selection_origin") or "")
    explicit_submission = bool(native and not recovered_submission) or bool(
        'task_outcome' not in result and runtime_success
        and (
            model_confirmed
            or (
                action_kind in {"execute_script", "publish_candidate"}
                and action_origin in {"model", "recovery"}
            )
            or (
                not completion_action
                and result.get("selected_attempt") is not None
            )
        )
    )
    publication_verified = bool(native) or publication.get("status") == "published"
    if not publication and (selected_evidence := _selected_attempt_record(result)) is not None:
        nested_publication = selected_evidence.get("candidate_publication")
        nested_action = selected_evidence.get("completion_action")
        if isinstance(nested_publication, dict) and isinstance(nested_action, dict):
            # This only corrects an audit flag; completion/submission admission
            # above stays unchanged. A different/unselected candidate or a mere
            # existing file cannot be reported as verified publication.
            candidate_id = nested_publication.get("candidate_id")
            publication_verified = bool(
                runtime_success and nested_publication.get("status") == "published"
                and isinstance(candidate_id, str) and candidate_id
                and candidate_id == nested_action.get("candidate_id")
                and nested_action.get("kind") == "publish_candidate"
                and nested_action.get("selection_origin") in {"model", "recovery"}
                and selected_evidence.get("model_confirmed_submission") is True
            )
    if runtime_success and (explicit_submission or recovered_submission) and artifact_available:
        completion_status = "delivered"
    elif artifact_available:
        completion_status = "artifact_without_submission"
    elif runtime_success:
        completion_status = "submission_without_readable_artifact"
    else:
        completion_status = "not_delivered"
    return {
        "artifact_available": artifact_available,
        "explicit_submission": explicit_submission,
        "recovered_submission": recovered_submission,
        **({'native_submission_evidence': native} if native else {}),
        "publication_verified": publication_verified,
        "completion_status": completion_status,
    }


def _runtime_recovery_facts(result: dict[str, Any]) -> dict[str, Any]:
    """Project the SDK's direct execution evidence into benchmark state.

    The legacy public status remains ``infra_failure`` for compatibility.
    ``operational_status`` is the recoverable state consumed by scheduling and
    reporting; it must not be inferred from stderr text.
    """

    direct_event = result.get("runtime_control_event")
    if isinstance(direct_event, dict):
        decision = str(direct_event.get("decision") or "")
        execution_event = direct_event.get("execution_event")
        event = execution_event if isinstance(execution_event, dict) else direct_event
        operational_status = {
            "recover_locally": "awaiting_recovery",
            "fail_harness": "harness_failure",
            "pause_external": "awaiting_recovery",
            "pause_diagnosis": "awaiting_diagnosis",
            "stop_resource_limit": "resource_limit",
        }.get(decision)
        if operational_status is not None:
            return {
                "operational_status": operational_status,
                "failure_origin": str(event.get("origin") or "unknown"),
                "recovery_status": operational_status,
                "last_execution_stage": str(event.get("stage") or "unknown"),
                "last_execution_code": str(event.get("code") or "unknown"),
                "dispatch_decision": decision,
                "logical_candidate_count": None,
                "physical_execution_count": None,
            }

    termination = result.get("termination_report")
    if (
        result.get("success") is False
        and isinstance(termination, dict)
        and termination.get("reason") == "provider_request_recovery_exhausted"
    ):
        # A terminated provider query is not a completed model answer.  The
        # SDK may have observed side effects before losing progress, so this
        # evidence does not authorize replaying the entire task either.
        return {
            "operational_status": "awaiting_diagnosis",
            "failure_origin": "unknown",
            "recovery_status": "awaiting_diagnosis",
            "last_execution_stage": "provider_query",
            "last_execution_code": "provider_request_recovery_exhausted",
            "dispatch_decision": "pause_diagnosis",
            "logical_candidate_count": None,
            "physical_execution_count": None,
        }

    report = result.get("candidate_probe_report")
    if not isinstance(report, dict):
        return {}
    physical = report.get("physical_executions")
    if not isinstance(physical, list) or not physical:
        return {}
    latest = physical[-1] if isinstance(physical[-1], dict) else {}
    event = latest.get("execution_event")
    if not isinstance(event, dict):
        return {}
    if latest.get("logical_candidate_consumed") is not False:
        return {}
    if event.get("state") not in {"failed", "interrupted"}:
        return {}
    origin = str(event.get("origin") or "unknown")
    decision = str(latest.get("dispatch_decision") or "")
    decision_status = {
        "recover_locally": "awaiting_recovery",
        "fail_harness": "harness_failure",
        "pause_external": "awaiting_recovery",
        "pause_diagnosis": "awaiting_diagnosis",
    }
    operational_status = decision_status.get(decision)
    if operational_status is None:
        # Explicit compatibility for historical v1 records only. New records
        # are never reclassified from error strings or ad-hoc field names.
        if event.get("schema_version") not in {None, "", "tableflow.processing.execution-event.v1"}:
            return {}
        recovery = str(event.get("recovery") or "")
        if origin == "harness":
            operational_status = "harness_failure"
        elif recovery == "retry_same_request" and event.get("side_effects") == "none":
            operational_status = "awaiting_recovery"
        else:
            operational_status = "awaiting_diagnosis"
    return {
        "operational_status": operational_status,
        "failure_origin": origin,
        "recovery_status": operational_status,
        "last_execution_stage": str(event.get("stage") or "unknown"),
        "last_execution_code": str(event.get("code") or "unknown"),
        "dispatch_decision": decision or None,
        "logical_candidate_count": int(report.get("execution_count") or 0),
        "physical_execution_count": int(report.get("physical_execution_count") or 0),
    }


def _readable_workbook(path: Path) -> bool:
    if not path.is_file() or path.stat().st_size == 0:
        return False
    try:
        workbook = load_workbook(path, read_only=True, data_only=False)
        workbook.close()
        return True
    except Exception:
        return False


def _readable_artifact(path: Path, kind: str) -> bool:
    if kind == "workbook":
        return _readable_workbook(path)
    if kind != "csv" or not path.is_file() or path.stat().st_size == 0:
        return False
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            return next(csv.reader(handle), None) is not None
    except (OSError, UnicodeError, csv.Error):
        return False


def _recover_prior_committed_checkpoint(
    request: AdapterRequest,
) -> dict[str, Any] | None:
    """Resume a provider-interrupted task from an explicitly committed artifact.

    The Processing runtime owns the checkpoint decision.  The benchmark
    adapter only collects a prior artifact when the prior attempt was marked
    as retryable infrastructure failure and durable runtime evidence says the
    exact artifact was usable and execution-verified.  A formally committed
    checkpoint is required. Execution verification alone does not establish a
    submission; interrupted candidates require continuation of the model session.
    """

    started = time.perf_counter()
    current_attempt = request.log_dir.parent
    task_root = current_attempt.parent
    if not task_root.is_dir():
        return None
    prior_attempts = sorted(
        (
            path
            for path in task_root.glob("attempt_*")
            if path.is_dir() and path != current_attempt
        ),
        reverse=True,
    )
    for prior_attempt in prior_attempts:
        record_path = prior_attempt / "record.json"
        try:
            record = json.loads(record_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            continue
        if not (
            isinstance(record, dict)
            and record.get("status") == "infra_failure"
            and record.get("retryable") is True
        ):
            continue
        runtime_root = _recorded_private_runtime_root(prior_attempt)
        manifests = sorted(
            (runtime_root / ".p").glob("*/workspace/workspace_manifest.json"),
            reverse=True,
        )
        for manifest_path in manifests:
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError):
                continue
            if not isinstance(manifest, dict):
                continue
            committed_id = str(manifest.get("committed_id") or "")
            versions = manifest.get("versions")
            if not committed_id or not isinstance(versions, list):
                continue
            committed = next(
                (
                    item
                    for item in versions
                    if isinstance(item, dict)
                    and str(item.get("candidate_id") or "") == committed_id
                ),
                None,
            )
            if not isinstance(committed, dict) or not (
                committed.get("committed") is True
                and committed.get("artifact_usable") is True
                and committed.get("execution_verified") is True
            ):
                continue
            probe_dir = str(committed.get("probe_dir") or "").strip()
            if not probe_dir or Path(probe_dir).name != probe_dir:
                continue
            candidate_root = manifest_path.parent.parent / probe_dir / "o"
            suffix = "*.xlsx" if request.artifact_kind == "workbook" else "*.csv"
            readable = [
                path
                for path in sorted(candidate_root.glob(suffix))
                if _readable_artifact(path, request.artifact_kind)
            ]
            if len(readable) != 1:
                continue
            destination = request.workspace.output_path
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(readable[0], destination)
            evidence = {
                "schema_version": (
                    "tableflow.processing.committed_checkpoint_recovery.v1"
                ),
                "prior_attempt": prior_attempt.name,
                "prior_record": str(record_path),
                "prior_status": "infra_failure",
                "prior_retryable": True,
                "committed_checkpoint_id": committed_id,
                "artifact_usable": True,
                "execution_verified": True,
                "source_artifact": str(readable[0]),
                "recovered_output": str(destination),
                "new_provider_calls": 0,
                "duration_sec": round(time.perf_counter() - started, 6),
            }
            request.log_dir.mkdir(parents=True, exist_ok=True)
            (request.log_dir / "committed_checkpoint_recovery.json").write_text(
                json.dumps(evidence, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            return evidence
        # Successful execution does not establish a model submission. Only the
        # explicit committed checkpoint above may be collected without resuming.
    return None


def _latest_verified_interrupted_candidate(
    runtime_root: Path,
) -> tuple[Path, dict[str, Any]] | None:
    candidates: list[tuple[int, Path, dict[str, Any]]] = []
    for candidate_path in (runtime_root / ".p").glob("*/p*/candidate.json"):
        try:
            value = json.loads(candidate_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            continue
        if not isinstance(value, dict):
            continue
        execution = value.get("execution")
        if not (
            value.get("accepted") is True
            and value.get("artifact_usable") is True
            and value.get("execution_verified") is True
            and not list(value.get("factual_blockers") or [])
            and isinstance(execution, dict)
            and execution.get("ok") is True
            and int(execution.get("returncode") or 0) == 0
        ):
            continue
        output_root = candidate_path.parent / "o"
        readable = [
            path
            for path in sorted(output_root.glob("*.xlsx"))
            if _readable_artifact(path, "workbook")
        ]
        if len(readable) != 1:
            continue
        candidates.append(
            (int(value.get("probe_index") or 0), readable[0], value)
        )
    if not candidates:
        return None
    _probe_index, source, value = max(candidates, key=lambda item: item[0])
    return source, value


def _recorded_private_runtime_root(attempt_root: Path) -> Path:
    pointer_path = attempt_root / "logs" / "private_runtime.json"
    try:
        pointer = json.loads(pointer_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return attempt_root / "r"
    value = pointer.get("private_runtime_root") if isinstance(pointer, dict) else None
    if not isinstance(value, str) or not value.strip():
        return attempt_root / "r"
    candidate = Path(value).expanduser().resolve()
    private_parent = candidate.parent.parent
    if private_parent.name != ".processing-private" or not candidate.is_dir():
        return attempt_root / "r"
    return candidate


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
