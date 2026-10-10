from __future__ import annotations

import ast
import json
import logging
import re
import asyncio
import os
import copy
import hashlib
import time
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from types import SimpleNamespace

from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient
from claude_agent_sdk.types import AssistantMessage, ResultMessage, TextBlock, ToolUseBlock
from ..runtime.agent_selection import (
    select_agent_definitions,
    select_disallowed_tools,
    select_orchestrator_system_prompt,
)

from ..runtime.config import SDKProcessingConfig
from ..runtime.candidate_probe import CandidateProbeSession
from ..runtime.investigation import BashBackend
from ..runtime.models import SDKCompletionAction, SDKProcessingPayload
from ..runtime.formula_semantics import TaskFormulaRequirement
from ..runtime.operation_graph import (
    OperationGraphSession,
    validate_operation_graph,
)
from ..runtime.model_router import (
    ChatProviderError,
    call_openai_compatible_chat,
    call_anthropic_compatible_messages,
    messages_options,
    chat_tool_definitions,
    chat_usage_token_total,
    call_openai_compatible_text,
    is_openai_compatible_model,
    provider_base_url_from_env,
    provider_key_from_env,
)
from ..prompts.system_prompts import (
    CSV_RULE_BINDER_SYSTEM,
    CSV_NUMERIC_ORDER_REVIEWER_SYSTEM,
    CSV_SCHEMA_PROJECTOR_SYSTEM,
    CORE_R1_ORCHESTRATOR_SYSTEM,
    CORE_CHAT_ORCHESTRATOR_SYSTEM,
    ORCHESTRATOR_SYSTEM,
    PROCESSING_OUTPUT_SCHEMA,
    REPAIR_PROMPT_TEMPLATE,
    SHORT_CONTEXT_ORCHESTRATOR_SYSTEM,
    TABULAR_OPTIMIZER_SYSTEM,
    ULTRA_COMPACT_ORCHESTRATOR_SYSTEM,
    WORKBOOK_EDITOR_SYSTEM,
)
from .subagents import build_subagents
from ..tools import build_processing_mcp_server
from ..tools.observation_transport import coordinate_model_text, continuation_model_text, error_model_text, _json_equal

logger = logging.getLogger(__name__)
_PROJECT_ROOT = Path(__file__).resolve().parents[2]

_FENCE_RE = re.compile(r"```json\s*(\{.*?\})\s*```", re.DOTALL)
_LOOSE_RE = re.compile(
    r"(\{.*\"(?:final_script|selected_candidate_id|completion_status)\".*\})",
    re.DOTALL,
)
_PYTHON_FENCE_RE = re.compile(r"```(?:python|py)\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)
_PLAN_ONLY_PAYLOAD_MARKERS = (
    '"operation_plan"',
    '"task_contract"',
    '"output_contract"',
    '"join_requirements"',
    '"sort_requirements"',
)
_SCRIPT_PROTOCOL_MARKERS = (
    "argparse",
    "--input",
    "--output_path_dir",
    "to_csv",
    "save(",
)
_TRANSIENT_PROVIDER_PATTERNS = (
    "API Error: 503",
    "API Error: 429",
    "429",
    "503",
    "rate limit",
    "rate limited",
    "overloaded",
    "temporarily unavailable",
    "server-side issue",
    "timed out",
    "timeout",
    "connection reset",
    "connection aborted",
)
_NON_RETRYABLE_PROVIDER_PATTERNS = (
    "no available accounts",
    "token revoked",
    "authentication token has been invalidated",
    "unauthorized",
    "invalid api key",
    "pricing restriction",
    "supporting model",
)
_PARSER_COMPAT_PATCHED = False


def _install_sdk_parser_compat_shim() -> None:
    """Tolerate Anthropic-compatible thinking blocks without signatures.

    Some OpenAI/GPT-to-Anthropic proxy responses include a `thinking` content
    block but omit Anthropic's native `signature` field. Claude Agent SDK treats
    that as a hard parse error before runtime can receive the actual answer. The
    shim only fills a missing signature on thinking blocks; it does not alter
    tool calls, text blocks, usage, or final result messages.
    """
    global _PARSER_COMPAT_PATCHED
    if _PARSER_COMPAT_PATCHED:
        return
    try:
        import claude_agent_sdk._internal.message_parser as message_parser
        import claude_agent_sdk.client as sdk_client
    except Exception:
        return

    original = message_parser.parse_message
    if getattr(original, "_dataflow_thinking_signature_compat", False):
        _PARSER_COMPAT_PATCHED = True
        return

    def parse_message_compat(data: dict[str, Any]) -> Any:
        patched_data = data
        try:
            if isinstance(data, dict) and data.get("type") == "assistant":
                message = data.get("message")
                content = message.get("content") if isinstance(message, dict) else None
                if isinstance(content, list) and any(
                    isinstance(block, dict)
                    and block.get("type") == "thinking"
                    and "signature" not in block
                    for block in content
                ):
                    patched_data = copy.deepcopy(data)
                    for block in patched_data.get("message", {}).get("content", []):
                        if isinstance(block, dict) and block.get("type") == "thinking":
                            block.setdefault("thinking", block.get("text", ""))
                            block.setdefault("signature", "")
        except Exception:
            patched_data = data
        return original(patched_data)

    setattr(parse_message_compat, "_dataflow_thinking_signature_compat", True)
    message_parser.parse_message = parse_message_compat
    sdk_client.parse_message = parse_message_compat
    _PARSER_COMPAT_PATCHED = True


def _stringify_payload_item(item: Any) -> str:
    if isinstance(item, str):
        return item
    if isinstance(item, dict):
        if "check" in item and "status" in item:
            return f"{item.get('check')} ({item.get('status')})"
        return json.dumps(item, ensure_ascii=False, sort_keys=True)
    return str(item)


def _normalize_payload_for_schema(payload: Any) -> Any:
    if not isinstance(payload, dict):
        return payload
    normalized = dict(payload)
    for field_name in ("self_checks", "assumptions"):
        value = normalized.get(field_name)
        if isinstance(value, list):
            normalized[field_name] = [_stringify_payload_item(item) for item in value]
    operation_plan = normalized.get("operation_plan")
    if isinstance(operation_plan, list):
        normalized["operation_plan"] = [
            item if isinstance(item, dict) else {"step": index + 1, "description": str(item)}
            for index, item in enumerate(operation_plan)
        ]
    task_formula_graph = normalized.get("task_formula_graph")
    if isinstance(task_formula_graph, dict):
        normalized_graph = dict(task_formula_graph)
        normalized_requirements: list[Any] = []
        for requirement in normalized_graph.get("requirements") or []:
            if not isinstance(requirement, dict):
                normalized_requirements.append(requirement)
                continue
            normalized_requirement = dict(requirement)
            period = normalized_requirement.get("period")
            unit = normalized_requirement.get("unit")
            if isinstance(period, str) and period.strip():
                normalized_requirement["period"] = {"label": period.strip()}
            if isinstance(unit, str) and unit.strip():
                normalized_requirement["unit"] = {"label": unit.strip()}
            normalized_requirements.append(normalized_requirement)
        normalized_graph["requirements"] = normalized_requirements
        normalized["task_formula_graph"] = normalized_graph
    final_script = normalized.get("final_script")
    if isinstance(final_script, str):
        normalized["final_script"] = _normalize_final_script_text(final_script)
    return normalized


def _recover_payload_without_invalid_optional_metadata(
    payload: Any,
    *,
    validation_error: BaseException,
) -> tuple[SDKProcessingPayload | None, dict[str, Any] | None]:
    """Keep an executable payload when optional formula metadata is malformed.

    ``task_formula_graph`` is model-supplied evidence for diagnostics.  It is
    not part of the execution contract, so a bad optional entry (for example a
    requirement with an empty ``target_id``) must not turn an otherwise valid
    script into a format-repair turn.  We drop the malformed metadata as one
    unit and retain the validated execution fields.  If another required
    field is invalid, the fallback still fails and the original parse error is
    reported normally.
    """

    if not isinstance(payload, dict):
        return None, None
    execution_payload = dict(payload)
    graph = execution_payload.get("task_formula_graph")
    invalid_requirement_indexes: list[int] = []
    metadata_action = "ignored"
    ignored_fields: list[str] = []
    if isinstance(graph, dict) and isinstance(graph.get("requirements"), list):
        valid_requirements: list[dict[str, Any]] = []
        for index, requirement in enumerate(graph["requirements"]):
            if not isinstance(requirement, dict):
                invalid_requirement_indexes.append(index)
                continue
            try:
                TaskFormulaRequirement.model_validate(requirement)
            except Exception:
                invalid_requirement_indexes.append(index)
                continue
            valid_requirements.append(requirement)
        if valid_requirements and invalid_requirement_indexes:
            filtered_graph = dict(graph)
            filtered_graph["requirements"] = valid_requirements
            execution_payload["task_formula_graph"] = filtered_graph
            metadata_action = "filtered"
        elif invalid_requirement_indexes:
            execution_payload.pop("task_formula_graph", None)
    else:
        execution_payload.pop("task_formula_graph", None)
    try:
        parsed = SDKProcessingPayload.model_validate(execution_payload)
    except Exception:
        parsed = None

    # Optional metadata must never force a format-repair turn when the
    # execution action is valid.  First try dropping the field implicated by
    # the model's schema, then use a conservative metadata-only fallback for a
    # payload containing several malformed optional fields. Execution and
    # delivery fields (final_script/selected_candidate_id/output_files) are
    # never removed or coerced here: an invalid declaration must receive an
    # explicit format repair rather than being silently treated as omitted.
    optional_fields = (
        "task_formula_graph",
        "operation_graph",
        "operation_graph_validation",
        "task_contract",
        "operation_plan",
        "self_checks",
        "assumptions",
        "summary",
    )
    if parsed is None:
        for field_name in optional_fields:
            if field_name not in execution_payload:
                continue
            trial = dict(execution_payload)
            trial.pop(field_name, None)
            try:
                parsed = SDKProcessingPayload.model_validate(trial)
            except Exception:
                continue
            execution_payload = trial
            ignored_fields.append(field_name)
            break
    if parsed is None:
        trial = dict(execution_payload)
        for field_name in optional_fields:
            if field_name in trial:
                trial.pop(field_name, None)
                ignored_fields.append(field_name)
        try:
            parsed = SDKProcessingPayload.model_validate(trial)
            execution_payload = trial
        except Exception:
            return None, None
    if metadata_action == "filtered" or ignored_fields:
        action = "filtered" if metadata_action == "filtered" else "ignored"
        fields = list(ignored_fields)
        if metadata_action == "filtered" and "task_formula_graph.requirements" not in fields:
            fields.append("task_formula_graph.requirements")
        return parsed, {
            "field": ",".join(fields) if fields else "task_formula_graph",
            "action": action,
            "reason": "invalid_optional_metadata_entries" if metadata_action == "filtered" else "invalid_optional_metadata",
            "message": (
                "Invalid optional metadata was ignored; valid execution fields "
                "were retained."
            ),
            "invalid_requirement_indexes": invalid_requirement_indexes,
            "original_error_type": type(validation_error).__name__,
        }
    return parsed, {
        "field": "task_formula_graph",
        "action": "ignored",
        "reason": "invalid_optional_metadata",
        "message": (
            "Optional task_formula_graph was ignored after schema validation "
            "failed; the execution payload remained valid."
        ),
        "original_error_type": type(validation_error).__name__,
    }


def _normalize_final_script_text(script: str) -> str:
    """Recover scripts that were JSON-escaped twice by an Anthropic-compatible backend."""
    if not script:
        return script
    candidates: list[str] = []
    if "\\n" in script and script.count("\n") <= 1 and re.search(r"(import|from|def|class|if __name__).+\\n", script, flags=re.DOTALL):
        candidates.append(
            script.replace("\\r\\n", "\n")
            .replace("\\n", "\n")
            .replace("\\t", "\t")
        )
    quote_unescaped = script.replace('\\"', '"').replace("\\'", "'")
    if quote_unescaped != script:
        candidates.append(quote_unescaped)
    for candidate in list(candidates):
        if '\\"' in candidate or "\\'" in candidate:
            candidates.append(candidate.replace('\\"', '"').replace("\\'", "'"))
    for candidate in candidates:
        if _looks_like_processing_script(candidate) and _script_compiles(candidate):
            return candidate
    return script


def _looks_like_processing_script(script: str) -> bool:
    lowered = script.lower()
    return (
        "argparse" in lowered
        and "--input" in script
        and "--output_path_dir" in script
        # A complete workbook-API script persists through ``open_workbook``'s
        # context manager and therefore has no explicit save()/to_csv().
        # Keep the protocol check structural; do not reject a valid native
        # workbook candidate as an empty solution.
        and (
            "to_csv" in lowered
            or "save(" in lowered
            or "open_workbook" in lowered
            or "tableflow_workbook" in lowered
        )
    )


def _script_compiles(script: str) -> bool:
    try:
        compile(script, "<sdk_final_script>", "exec")
    except SyntaxError:
        return False
    return True


def _looks_like_plan_only_payload(text: str) -> bool:
    """Detect contract/plan JSON that never delivered executable code.

    This is a protocol failure, not a table-semantics failure: the right
    response is to force a script-only repair instead of asking for more
    contracts, validators, or lessons.
    """
    lowered = (text or "").lower()
    if not lowered:
        return False
    has_plan_markers = any(marker in lowered for marker in _PLAN_ONLY_PAYLOAD_MARKERS)
    has_script_markers = all(marker in lowered for marker in ("argparse", "--input", "--output_path_dir"))
    has_python_fence = bool(_PYTHON_FENCE_RE.search(text or ""))
    return bool(has_plan_markers and not (has_script_markers or has_python_fence))


def _script_protocol_marker_count(text: str) -> int:
    lowered = (text or "").lower()
    return sum(1 for marker in _SCRIPT_PROTOCOL_MARKERS if marker in lowered)


@dataclass
class SDKProcessingArtifacts:
    transcript: list[dict[str, Any]] = field(default_factory=list)
    final_text: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    usage: dict[str, Any] = field(default_factory=dict)
    total_cost_usd: float = 0.0
    duration_ms: int = 0
    num_turns: int = 0
    repaired: bool = False
    parse_error: str | None = None
    payload_parse_reports: list[dict[str, Any]] = field(default_factory=list)
    candidate_probe_report: dict[str, Any] = field(default_factory=dict)
    # Private runtime hand-off for a selected immutable candidate.  It is
    # deliberately not included in the public candidate report or model
    # prompt; the outer runner uses it only to publish the exact executed
    # artifact without executing it again.
    candidate_submission: dict[str, Any] = field(default_factory=dict)
    # Physical execution admission is runtime-owned evidence.  Keeping the
    # latest gate on the artifact bundle lets the outer final-script path honor
    # the same safety decision after candidate work or a repair hand-off.
    execution_gate: dict[str, Any] = field(default_factory=dict)
    completion_action: SDKCompletionAction | None = None
    runtime_control_event: dict[str, Any] = field(default_factory=dict)
    runtime_submission_event: dict[str, Any] = field(default_factory=dict)

    def merge(self, other: "SDKProcessingArtifacts") -> None:
        self.transcript.extend(other.transcript)
        self.tool_calls.extend(other.tool_calls)
        self.final_text = other.final_text or self.final_text
        self.total_cost_usd += float(other.total_cost_usd or 0.0)
        self.duration_ms += int(other.duration_ms or 0)
        self.num_turns += int(other.num_turns or 0)
        self.repaired = self.repaired or other.repaired
        self.payload_parse_reports.extend(other.payload_parse_reports)
        if other.candidate_probe_report:
            self.candidate_probe_report = dict(other.candidate_probe_report)
        if other.candidate_submission:
            self.candidate_submission = dict(other.candidate_submission)
        if other.execution_gate:
            self.execution_gate = dict(other.execution_gate)
        if other.completion_action is not None:
            self.completion_action = other.completion_action
        if other.runtime_control_event:
            self.runtime_control_event = dict(other.runtime_control_event)
        if other.runtime_submission_event:
            self.runtime_submission_event = dict(other.runtime_submission_event)
        if other.parse_error:
            self.parse_error = other.parse_error
        for key, value in (other.usage or {}).items():
            if key == "accounting_complete":
                self.usage[key] = self.usage.get(key, True) is True and value is True
            elif isinstance(value, (int, float)) and not isinstance(value, bool):
                self.usage[key] = self.usage.get(key, 0) + value


def _collect_text(message: AssistantMessage) -> str:
    parts: list[str] = []
    for block in message.content:
        if isinstance(block, TextBlock):
            parts.append(block.text)
    return "\n".join(parts)


def _merge_result_usage(artifacts: SDKProcessingArtifacts, result: ResultMessage | None) -> None:
    if result is None:
        return
    artifacts.duration_ms += int(getattr(result, "duration_ms", 0) or 0)
    artifacts.num_turns += int(getattr(result, "num_turns", 0) or 0)
    artifacts.total_cost_usd += float(getattr(result, "total_cost_usd", 0.0) or 0.0)
    usage = getattr(result, "usage", None) or {}
    for key, value in usage.items():
        if isinstance(value, (int, float)):
            artifacts.usage[key] = artifacts.usage.get(key, 0) + value


def _try_parse_payload(text: str) -> SDKProcessingPayload | None:
    parsed, _report = _try_parse_payload_with_report(text)
    return parsed


def _completion_action_error(payload: SDKProcessingPayload) -> str:
    has_script = bool(str(payload.final_script or "").strip())
    has_candidate = bool(str(payload.selected_candidate_id or "").strip())
    if payload.completion_status != "completed":
        if has_script or has_candidate or payload.output_files:
            return "non_delivery_status_must_not_submit_artifacts"
        details = payload.questions if payload.completion_status == "needs_clarification" else payload.limitations
        if not payload.summary.strip() or not details or any(not text.strip() for text in details):
            return "non_delivery_status_requires_summary_and_details"
        return ""
    if has_script and has_candidate:
        return "completion_action_must_not_include_both_script_and_candidate"
    if not has_script and not has_candidate:
        return "completion_action_requires_script_or_candidate"
    return ""


def _try_parse_payload_with_report(text: str) -> tuple[SDKProcessingPayload | None, dict[str, Any]]:
    report: dict[str, Any] = {
        "schema_version": "dataflow.sdk_payload_parse_report.v1",
        "candidate_count": 0,
        "selected_candidate_index": None,
        "selected_policy": "last_complete_payload",
        "selected_source": "",
        "self_correction_detected": False,
        "stale_draft_overridden": False,
        "plan_only_json_detected": False,
        "script_protocol_marker_count": 0,
        "candidates": [],
        "rejected_candidates": [],
        "optional_metadata_warnings": [],
    }
    if not text:
        report["parse_error"] = "empty_text"
        return None, report
    candidates: list[SDKProcessingPayload] = []
    for regex in (_FENCE_RE, _LOOSE_RE):
        source = "fenced_json" if regex is _FENCE_RE else "loose_json"
        candidate_reports: list[dict[str, Any]] = []
        for match_index, match in enumerate(regex.finditer(text), start=1):
            try:
                payload = json.loads(match.group(1))
            except Exception as exc:
                report["rejected_candidates"].append(
                    {
                        "source": source,
                        "match_index": match_index,
                        "stage": "json_decode",
                        "error_type": type(exc).__name__,
                        "message": str(exc)[:500],
                    }
                )
                continue
            normalized_payload = _normalize_payload_for_schema(payload)
            try:
                parsed = SDKProcessingPayload.model_validate(normalized_payload)
            except Exception as exc:
                parsed, optional_metadata_warning = _recover_payload_without_invalid_optional_metadata(
                    normalized_payload,
                    validation_error=exc,
                )
                if parsed is not None and optional_metadata_warning is not None:
                    report["optional_metadata_warnings"].append(
                        {
                            "source": source,
                            "match_index": match_index,
                            **optional_metadata_warning,
                        }
                    )
                else:
                    parsed = None
                if parsed is None:
                    validation_errors: list[dict[str, Any]] = []
                    errors_method = getattr(exc, "errors", None)
                    if callable(errors_method):
                        try:
                            for error in errors_method(include_input=False, include_url=False)[:12]:
                                validation_errors.append(
                                    {
                                        "location": [str(item) for item in error.get("loc") or []],
                                        "type": str(error.get("type") or ""),
                                        "message": str(error.get("msg") or "")[:300],
                                    }
                                )
                        except Exception:
                            validation_errors = []
                    report["rejected_candidates"].append(
                        {
                            "source": source,
                            "match_index": match_index,
                            "stage": "schema_validation",
                            "error_type": type(exc).__name__,
                            "errors": validation_errors,
                        }
                    )
                    continue
            action_error = _completion_action_error(parsed)
            if action_error:
                report["rejected_candidates"].append(
                    {
                        "source": source,
                        "match_index": match_index,
                        "stage": "completion_action_validation",
                        "message": action_error,
                    }
                )
                continue
            candidates.append(parsed)
            candidate_reports.append(_payload_candidate_report(parsed, source=source, match_index=match_index))
        if candidates:
            # Claude-style agents sometimes draft a JSON payload, notice a
            # table-contract contradiction in the same answer, and emit a
            # corrected final payload. Prefer the last complete payload so the
            # parser preserves that in-response self-correction instead of
            # executing an earlier stale draft.
            report["candidate_count"] = len(candidates)
            report["selected_candidate_index"] = len(candidates)
            report["selected_source"] = source
            report["candidates"] = candidate_reports
            report["self_correction_detected"] = len(candidates) > 1
            report["stale_draft_overridden"] = _stale_payload_overridden(candidate_reports)
            report["selected_script_sha256"] = candidate_reports[-1].get("script_sha256", "")
            report["selected_summary_preview"] = candidate_reports[-1].get("summary_preview", "")
            return candidates[-1], report
    python_candidates: list[SDKProcessingPayload] = []
    python_reports: list[dict[str, Any]] = []
    for match_index, match in enumerate(_PYTHON_FENCE_RE.finditer(text), start=1):
        fenced_text = match.group(1).strip()
        script, assignment_unwrapped = _unwrap_final_script_assignment(fenced_text)
        if not _looks_like_processing_script(script) or not _script_compiles(script):
            continue
        payload = SDKProcessingPayload(
            summary="Recovered complete Python script from fenced code output.",
            final_script=script,
            output_files=["gt.csv"] if "to_csv" in script.lower() else [],
            self_checks=["parser accepted complete fenced python repair output"],
        )
        python_candidates.append(payload)
        candidate_report = _payload_candidate_report(
            payload,
            source="fenced_python",
            match_index=match_index,
        )
        candidate_report["final_script_assignment_unwrapped"] = assignment_unwrapped
        python_reports.append(candidate_report)
    if python_candidates:
        report["candidate_count"] = len(python_candidates)
        report["selected_candidate_index"] = len(python_candidates)
        report["selected_source"] = "fenced_python"
        report["candidates"] = python_reports
        report["self_correction_detected"] = len(python_candidates) > 1
        report["stale_draft_overridden"] = _stale_payload_overridden(python_reports)
        report["selected_script_sha256"] = python_reports[-1].get("script_sha256", "")
        report["selected_summary_preview"] = python_reports[-1].get("summary_preview", "")
        return python_candidates[-1], report
    report["parse_error"] = "no_complete_final_script_payload"
    report["plan_only_json_detected"] = _looks_like_plan_only_payload(text)
    report["script_protocol_marker_count"] = _script_protocol_marker_count(text)
    if report["plan_only_json_detected"]:
        report["protocol_failure_family"] = "plan_only_without_final_script"
    return None, report


def _unwrap_final_script_assignment(text: str) -> tuple[str, bool]:
    """Unwrap only a literal ``final_script = \"\"\"...\"\"\"`` fence.

    Some models label a Python fence correctly but wrap the runnable script in
    a variable assignment. Executing that wrapper would only create a string
    and no workbook. The unwrap is deliberately structural: one literal
    assignment is accepted; mixed code, expressions, or computed values are
    left untouched and fail the normal artifact-script checks.
    """

    try:
        tree = ast.parse(text, filename="<sdk-final-script-fence>", mode="exec")
    except SyntaxError:
        return text, False
    body = list(tree.body)
    if len(body) != 1 or not isinstance(body[0], (ast.Assign, ast.AnnAssign)):
        return text, False
    assignment = body[0]
    if isinstance(assignment, ast.Assign):
        if len(assignment.targets) != 1:
            return text, False
        target = assignment.targets[0]
        value = assignment.value
    else:
        target = assignment.target
        value = assignment.value
    if not (
        isinstance(target, ast.Name)
        and target.id == "final_script"
        and isinstance(value, ast.Constant)
        and isinstance(value.value, str)
    ):
        return text, False
    source = ast.get_source_segment(text, value) or ""
    for quote in ('"""', "'''"):
        if source.startswith(quote) and source.endswith(quote):
            # Preserve the source spelling inside the wrapper. Evaluating the
            # outer literal would collapse one escape layer (for example
            # ``\\\\n`` to ``\\n``) and falsely change an executed script.
            return source[len(quote) : -len(quote)], True
    return value.value, True


def _payload_candidate_report(payload: SDKProcessingPayload, *, source: str, match_index: int) -> dict[str, Any]:
    script = payload.final_script or ""
    return {
        "source": source,
        "match_index": match_index,
        "summary_preview": (payload.summary or "")[:220],
        "script_sha256": hashlib.sha256(script.encode("utf-8", errors="ignore")).hexdigest() if script else "",
        "script_chars": len(script),
        "selected_candidate_id": str(payload.selected_candidate_id or ""),
        "looks_like_processing_script": _looks_like_processing_script(script),
        "output_files": list(payload.output_files or [])[:6],
    }


def _stale_payload_overridden(candidate_reports: list[dict[str, Any]]) -> bool:
    if len(candidate_reports) < 2:
        return False
    first_hash = candidate_reports[0].get("script_sha256")
    last_hash = candidate_reports[-1].get("script_sha256")
    return bool(first_hash and last_hash and first_hash != last_hash)


def _is_transient_provider_text(text: str) -> bool:
    # Legacy SDK synthetic errors have an explicit transport prefix. Never
    # search assistant scripts, workbook values or arbitrary tracebacks.
    value = (text or "").strip()
    if not re.match(
        r"^(?:API Error:\s*(?:429|50[234])\b|(?:429|50[234])\s+(?:service|rate|too many)|"
        r"provider (?:query|request|transport) (?:timed out|failed|halted)|"
        r"transient provider error from Claude SDK backend:)", value, re.IGNORECASE,
    ):
        return False
    lowered = value.lower()
    if any(pattern in lowered for pattern in _NON_RETRYABLE_PROVIDER_PATTERNS):
        return False
    return any(pattern.lower() in lowered for pattern in _TRANSIENT_PROVIDER_PATTERNS)


def _is_transient_provider_exception(exc: BaseException) -> bool:
    status = getattr(exc, "status_code", None)
    if status in {429, 502, 503, 504}:
        return True
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    # SDK transport exceptions can wrap another exception. Do not treat a
    # generated-code ValueError/NameError containing 'timeout' as transport.
    return isinstance(exc, RuntimeError) and (
        _is_transient_provider_text(str(exc))
        or bool(re.match(r"^(?:connection reset by peer|connection aborted|connection refused)\b", str(exc), re.IGNORECASE))
    )


def _raise_if_transient_provider_text(text: str) -> None:
    if _is_transient_provider_text(text):
        excerpt = (text or "").strip().replace("\n", " ")[:500]
        raise RuntimeError(f"transient provider error from Claude SDK backend: {excerpt}")


def _collect_public_entities(prompt_payload: dict[str, Any]) -> tuple[str, ...]:
    """Collect literal public/profile entities without interpreting task semantics."""

    entities: list[str] = []
    for item in prompt_payload.get("workspace_manifest") or []:
        if not isinstance(item, dict):
            continue
        entities.extend(
            str(item.get(key) or "")
            for key in ("local_name", "source_path", "workspace_path")
        )
    profile = prompt_payload.get("data_profiling")
    scalar_keys = {
        "column",
        "column_name",
        "name",
        "sheet",
        "sheet_name",
        "range",
        "table",
        "table_name",
        "named_range",
        "path",
    }
    collection_keys = {
        "columns",
        "column_names",
        "headers",
        "sheet_names",
        "ranges",
        "table_names",
        "named_ranges",
    }
    stack = [profile]
    while stack:
        value = stack.pop()
        if isinstance(value, dict):
            sheet = str(value.get("sheet") or value.get("sheet_name") or "").strip()
            coordinate_range = str(value.get("range") or "").strip()
            if sheet and coordinate_range:
                entities.append(
                    coordinate_range
                    if "!" in coordinate_range
                    else f"{sheet}!{coordinate_range}"
                )
            for key, child in value.items():
                normalized_key = str(key).casefold()
                if normalized_key in scalar_keys:
                    if isinstance(child, (str, int, float)):
                        entities.append(str(child))
                elif normalized_key in collection_keys and isinstance(child, (list, tuple, set)):
                    entities.extend(
                        str(item)
                        for item in child
                        if isinstance(item, (str, int, float)) and str(item).strip()
                    )
                stack.append(child)
        elif isinstance(value, list):
            stack.extend(value)
    return tuple(dict.fromkeys(item.strip() for item in entities if item.strip()))


def _collect_harness_write_hints(data_profiling: Any) -> list[dict[str, Any]]:
    """Collect public-profile locator hypotheses without promoting authority.

    Public workbook profiles already expose two useful, deliberately advisory
    locators: rectangular candidate regions and task-label-adjacent ranges.
    Keep their provenance so the candidate runtime can reconcile them with the
    model's own write declaration.  This function does not infer a new target
    from task prose and never marks a hint as a required write.
    """

    if not isinstance(data_profiling, dict):
        return []
    profiles: list[dict[str, Any]] = []
    for item in data_profiling.get("inputs") or []:
        if not isinstance(item, dict):
            continue
        profile = item.get("workbook_profile")
        if isinstance(profile, dict):
            profiles.append(profile)
        elif str(item.get("schema_version") or "").startswith(
            "dataflow.sdk_public_workbook_profile."
        ):
            profiles.append(item)

    hints: list[dict[str, Any]] = []
    for profile in profiles:
        for sheet in profile.get("sheets") or []:
            if not isinstance(sheet, dict):
                continue
            sheet_name = str(sheet.get("sheet") or "")
            if not sheet_name.strip():
                continue
            for region_key in ("candidate_target_regions", "search_regions"):
                for region in sheet.get(region_key) or []:
                    if not isinstance(region, dict):
                        continue
                    coordinate = str(region.get("range") or "").strip()
                    if not coordinate:
                        continue
                    hints.append(
                        {
                            "sheet": sheet_name,
                            "range": coordinate,
                            "confidence": str(region.get("confidence") or "candidate"),
                            "evidence": list(region.get("evidence") or [])[:12],
                            "source": "public_profile_region",
                            "authority": "advisory_search_hint_not_task_semantics",
                        }
                    )
            for anchor in sheet.get("task_label_anchors") or []:
                if not isinstance(anchor, dict):
                    continue
                ranges = [
                    *(anchor.get("candidate_write_ranges") or []),
                    *(anchor.get("search_ranges") or []),
                ]
                for coordinate in ranges:
                    if not str(coordinate or "").strip():
                        continue
                    hints.append(
                        {
                            "sheet": sheet_name,
                            "range": str(coordinate).strip(),
                            "confidence": "candidate",
                            "evidence": [
                                *(anchor.get("evidence") or []),
                                f"label_cell:{anchor.get('cell') or ''}",
                                f"label:{anchor.get('label') or ''}",
                            ][:12],
                            "source": "public_task_label_anchor",
                            "authority": "advisory_search_hint_not_task_semantics",
                        }
                    )

    unique: dict[tuple[str, str], dict[str, Any]] = {}
    for hint in hints:
        key = (
            str(hint.get("sheet") or "").casefold(),
            str(hint.get("range") or "").replace("$", "").upper(),
        )
        unique.setdefault(key, hint)
    return list(unique.values())[:80]


def _attach_validated_operation_graph(
    payload: SDKProcessingPayload,
    *,
    prompt_payload: dict[str, Any],
    parse_report: dict[str, Any],
    graph_session: OperationGraphSession | None = None,
) -> SDKProcessingPayload:
    graph = payload.operation_graph
    if graph is None and graph_session is not None:
        graph = graph_session.graph
    if graph is not None:
        observed_entities = list(_collect_public_entities(prompt_payload))
        if graph_session is not None:
            observed_entities.extend(graph_session.workbook_entities)
        validation = validate_operation_graph(
            graph,
            public_task=str(prompt_payload.get("task_objective") or ""),
            workbook_entities=observed_entities,
        )
        payload.operation_graph = validation.graph
        payload.operation_graph_validation = validation.model_dump(mode="json")
        payload.operation_plan = validation.graph.as_legacy_operation_plan()
        payload.operation_plan_source = "model_grounded_operation_graph"
        parse_report["operation_graph_present"] = True
        parse_report["operation_graph_structurally_valid"] = validation.structurally_valid
        parse_report["operation_graph_grounded"] = validation.grounded
        parse_report["operation_graph_issue_count"] = len(validation.issues)
        parse_report["operation_plan_source"] = payload.operation_plan_source
        parse_report["operation_plan_node_count"] = len(payload.operation_plan)
    elif payload.operation_plan:
        payload.operation_plan_source = payload.operation_plan_source or "legacy_model_plan"
        parse_report["operation_graph_present"] = False
        parse_report["legacy_operation_plan_present"] = True
    else:
        payload.operation_plan_source = "missing_model_graph"
        parse_report["operation_graph_present"] = False
        parse_report["operation_graph_missing_disposition"] = "optional_not_a_failure"
    return payload


def _build_prompt_payload(
    *,
    task_objective: str,
    score_rule: str,
    workspace_manifest: list[dict[str, Any]],
    workbook_task_contract: dict[str, Any],
    data_profiling: dict[str, Any],
    output_artifact_contract: dict[str, Any] | None = None,
    tabular_ir: dict[str, Any] | None = None,
    optimizer_plan: dict[str, Any] | None = None,
    repair_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    _ = score_rule  # Benchmark scoring metadata stays outside the runtime prompt boundary.
    # Legacy deterministic planners may still be supplied by an offline audit
    # caller, but the production orchestrator never creates one.  They stay in
    # private diagnostics and have no model-facing or control-flow authority.
    resolved_ir = dict(tabular_ir) if isinstance(tabular_ir, dict) else {}
    resolved_optimizer = dict(optimizer_plan) if isinstance(optimizer_plan, dict) else {}
    payload: dict[str, Any] = {
        "task_objective": task_objective,
        "workspace_manifest": workspace_manifest,
        "workbook_task_contract": workbook_task_contract,
        "data_profiling": data_profiling,
        "output_artifact_contract": _compact_output_artifact_contract(
            output_artifact_contract
        ),
        "tabular_ir": resolved_ir,
        "tabular_optimizer_plan": resolved_optimizer,
        # Compatibility alias for older compact-prompt and diagnostics readers.
        "query_optimizer_plan": resolved_optimizer,
    }
    if repair_context:
        payload["repair_context"] = _compact_repair_context_for_prompt(repair_context)
    if _env_flag("DF_PROCESSING_SDK_ULTRA_COMPACT_PROMPT"):
        return _compact_prompt_payload(payload)
    return payload


def _format_prompt_payload(payload: dict[str, Any]) -> str:
    prompt_payload = _prompt_safe_payload(payload)
    prefix = (
        "Public task payload follows. Internal heuristics and audit records are excluded. "
        "Use inspection and candidate execution when useful; when finished, return exactly "
        "one completion action.\n"
    )
    if _env_flag("DF_PROCESSING_SDK_ULTRA_COMPACT_PROMPT"):
        prefix = "Public task payload; follow the system contract.\n"
    return prefix + json.dumps(
        prompt_payload,
        ensure_ascii=False,
        separators=(",", ":"),
        default=str,
    )


def _prompt_safe_payload(payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {}
    compact = dict(payload)
    compact.pop("workspace_manifest", None)
    compact["input_inventory"] = _compact_workspace_manifest(
        payload.get("workspace_manifest")
    )
    compact["execution_contract"] = _public_execution_contract(
        payload.get("workspace_manifest"),
        payload.get("output_artifact_contract"),
    )
    if "data_profiling" in payload:
        compact["data_profiling"] = _compact_data_profile(payload.get("data_profiling"))
    if "data_profile" in payload:
        compact["data_profile"] = _compact_data_profile(payload.get("data_profile"))
    compact["output_artifact_contract"] = _compact_output_artifact_contract(
        payload.get("output_artifact_contract")
    )
    # Deterministic IR, optimizer guesses, and historical lessons remain in
    # run diagnostics. They are deliberately absent from the model's initial
    # semantic context so they cannot become self-fulfilling task facts.
    compact.pop("tabular_ir", None)
    compact.pop("tabular_optimizer_plan", None)
    compact.pop("query_optimizer_plan", None)
    compact.pop("runtime_memory_summary", None)
    compact.pop("experience_replay", None)
    compact.pop("public_contracts", None)
    return compact


def _compact_tabular_ir_for_prompt(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    nodes = []
    for node in value.get("nodes") or []:
        if not isinstance(node, dict):
            continue
        nodes.append(
            {
                key: node.get(key)
                for key in (
                    "node_id",
                    "source_rule",
                    "source_text",
                    "dependencies",
                    "input_tables",
                    "operations",
                    "primary_operation",
                    "parameters",
                    "columns_read",
                    "columns_created",
                    "columns_removed",
                    "rowset_semantics",
                    "grain_after",
                    "ordering_effect",
                    "null_policy",
                    "cardinality_expectation",
                    "confidence",
                )
                if node.get(key) not in (None, "", [], {})
            }
        )
    return {
        "schema_version": value.get("schema_version"),
        "modality": value.get("modality"),
        "numbered_rules": value.get("numbered_rules"),
        "inputs": value.get("inputs") or [],
        "nodes": nodes,
        "outputs": value.get("outputs") or [],
        "hard_constraints": value.get("hard_constraints") or [],
        "unresolved_ambiguities": value.get("unresolved_ambiguities") or [],
        "policy": value.get("policy") or {},
    }


def _compact_join_candidate(candidate: Any) -> dict[str, Any]:
    if not isinstance(candidate, dict):
        return {}
    return {
        key: candidate.get(key)
        for key in (
            "left_input",
            "right_input",
            "left_column",
            "right_column",
            "left_rows",
            "right_rows",
            "left_distinct",
            "right_distinct",
            "left_unique",
            "right_unique",
            "left_overlap_coverage",
            "right_overlap_coverage",
            "estimated_inner_rows",
            "estimated_materialized_bytes_lower_bound",
            "many_to_many",
            "optimizer_score",
            "selection_reasons",
            "rejection_reasons",
            "risk",
        )
        if candidate.get(key) not in (None, "", [], {})
    }


def _compact_optimizer_for_prompt(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    nodes = []
    for node in value.get("logical_plan") or []:
        if not isinstance(node, dict):
            continue
        compact_node = {
            key: node.get(key)
            for key in (
                "node_id",
                "source_rule",
                "logical_operator",
                "dependencies",
                "rowset_semantics",
                "grain_after",
                "column_lineage",
                "ordering_effect",
                "null_policy",
                "rewrite_policy",
                "downstream_required_columns",
                "schema_contract",
                "physical_plan",
                "validation_contract",
            )
            if node.get(key) not in (None, "", [], {})
        }
        selected = _compact_join_candidate(node.get("selected_public_binding"))
        if selected:
            compact_node["selected_public_binding"] = selected
        candidates = [_compact_join_candidate(item) for item in (node.get("join_candidates") or [])[:3]]
        candidates = [item for item in candidates if item]
        if candidates:
            compact_node["join_candidates"] = candidates
        rejected = [
            _compact_join_candidate(item)
            for item in node.get("rejected_join_candidates") or []
            if isinstance(item, dict) and ((item.get("risk") or {}).get("level") in {"high", "critical"})
        ][:3]
        if rejected:
            compact_node["rejected_high_risk_candidates"] = rejected
        nodes.append(compact_node)
    schema_plan = value.get("schema_plan") if isinstance(value.get("schema_plan"), dict) else {}
    return {
        "schema_version": value.get("schema_version"),
        "plan_sha256": value.get("plan_sha256"),
        "objective": value.get("objective") or [],
        "logical_plan": nodes,
        "optimizer_passes": value.get("optimizer_passes") or [],
        "global_risk": value.get("global_risk") or {},
        "execution_route": value.get("execution_route") or {},
        "schema_plan": {
            "schema_version": schema_plan.get("schema_version"),
            "final_expected_schema": schema_plan.get("final_expected_schema") or [],
            "final_schema_status": schema_plan.get("final_schema_status"),
            "ambiguities": schema_plan.get("ambiguities") or [],
            "policy": schema_plan.get("policy") or {},
        },
        "model_plan_requirements": value.get("model_plan_requirements") or {},
        "pre_execution_gates": value.get("pre_execution_gates") or [],
        "policy": value.get("policy") or {},
    }


def _format_initial_memory_header(payload: dict[str, Any]) -> str:
    """Historical lesson packets never enter first-pass semantic context."""

    del payload
    return ""

    packet, lessons, preflight, lesson_details = _initial_memory_packet_and_text(payload)
    selected_ids = [str(item) for item in packet.get("selected_lesson_ids") or [] if str(item).strip()]
    metadata_principle_ids = [
        str(item).strip()
        for item in payload.get("runtime_memory_summary", {}).get("internalized_principle_ids", []) or []
        if str(item).strip()
    ]
    metadata_skill_ids = [
        str(item).strip()
        for item in payload.get("runtime_memory_summary", {}).get("selected_skill_ids", []) or []
        if str(item).strip()
    ]
    metadata_lesson_ids = [
        str(item).strip()
        for item in payload.get("runtime_memory_summary", {}).get("candidate_lesson_ids", []) or []
        if str(item).strip()
    ]
    if not selected_ids and not metadata_principle_ids and not metadata_skill_ids and not metadata_lesson_ids:
        return ""
    lines = [
        "INTERNALIZED WORKFLOW MEMORY:",
        "- Principle and skill IDs are reusable workflow metadata; apply their methods only when public evidence supports them.",
    ]
    if metadata_principle_ids:
        lines.append(f"- internalized_principle_ids: {', '.join(metadata_principle_ids)}")
    if metadata_skill_ids:
        lines.append(f"- selected_skill_ids: {', '.join(metadata_skill_ids)}")
    if metadata_lesson_ids:
        lines.append(f"- candidate_lesson_ids_metadata_only: {', '.join(metadata_lesson_ids)}")
    if selected_ids:
        lines.extend(
            [
                "INITIAL EVIDENCE-BACKED HARD LESSONS:",
                f"- selected_lesson_ids: {', '.join(selected_ids)}",
            ]
        )
    if lesson_details:
        for detail in lesson_details[:3]:
            lesson_id = str(detail.get("lesson_id") or "").strip()
            prompt_lessons = [str(item).strip() for item in detail.get("prompt_lessons") or [] if str(item).strip()]
            preflight_checks = [str(item).strip() for item in detail.get("preflight_checks") or [] if str(item).strip()]
            for lesson in prompt_lessons[:3]:
                prefix = f"- obey[{lesson_id}]: " if lesson_id else "- obey: "
                lines.append(prefix + lesson)
            for check in preflight_checks[:1]:
                prefix = f"- before_code_check[{lesson_id}]: " if lesson_id else "- before_code_check: "
                lines.append(prefix + check)
    else:
        lesson_lines = [str(item).strip() for item in lessons if str(item).strip()][:3]
        preflight_lines = [str(item).strip() for item in preflight if str(item).strip()][: max(1, min(2, len(selected_ids)))]
        for lesson in lesson_lines:
            lines.append(f"- obey: {lesson}")
        for check in preflight_lines:
            lines.append(f"- before_code_check: {check}")
    lines.extend(_initial_hard_constraint_lines(selected_ids))
    lines.extend(
        [
            "- If public task text conflicts with a selected lesson, explain the conflict in self_checks and follow the public task text.",
            "- Do not silently override these lessons with intuition about table grain, join keys, or schema.",
        ]
    )
    return "\n".join(lines)


def _initial_hard_constraint_lines(selected_ids: list[str]) -> list[str]:
    """Emit short first-pass constraints only for lessons that passed public-evidence gates."""

    selected = {str(item).strip() for item in selected_ids if str(item).strip()}
    lines: list[str] = []
    if "csv_left_retention_join_policy" in selected:
        lines.extend(
            [
                "- JOIN PLAN LOCK: before final_script, self_checks must list every merge with join keys, pandas how, retention side, and row-count invariant.",
                "- JOIN PLAN LOCK: only explicit row-set wording such as retain/preserve/keep all rows or records from the left/current result requires a left join. Retaining all columns is a projection rule and does not preserve unmatched rows.",
                "- JOIN PLAN LOCK: invalid patterns under this lesson are pd.merge(..., how='inner'), .merge(..., how='inner'), or .merge(...) with omitted how for the retained step.",
                "- JOIN PLAN LOCK: matched records/results require an inner merge unless public text explicitly preserves unmatched left rows; quote the controlling row-set phrase in self_checks.",
                "- JOIN PLAN LOCK: for a left-preserving merge, assert len(after) >= len(before) before later explicit filters/appends; do not assert equality unless right-key uniqueness was verified.",
            ]
        )
    if "csv_explicit_join_key_contract" in selected:
        lines.extend(
            [
                "- JOIN KEY LOCK: if the public rule states exact join keys, every merge for that rule must use exactly those keys and no extra grain columns.",
                "- JOIN KEY LOCK: before final_script, self_checks must quote the public join-key phrase and compare it with the code merge key list.",
                "- JOIN KEY LOCK: include a machine-readable self check such as `MERGE_LEDGER: public_keys=[<quoted public key>]; code_keys=[<actual code key>]; extra_keys=[]` for every explicit public-key join.",
                "- JOIN KEY LOCK: do not add another key because it appears in both tables, matches an aggregate grain, or seems needed to avoid duplicate payload rows.",
                "- JOIN KEY LOCK: if an extra key seems necessary, keep the public-key merge and handle duplicate/right-grain payload after the merge, or stop and state missing public evidence.",
            ]
        )
    if "csv_public_rule_table_ledger" in selected:
        lines.extend(
            [
                "- RULE TABLE LEDGER LOCK: before final_script, self_checks must list every public rule-table input, its columns, rows used, and the code block that consumes it.",
                "- RULE TABLE LEDGER LOCK: if task text says merge/sort/format rules are provided in inputN.csv, the script must read that inputN.csv and derive the operation from its rows or assert row-level consistency before using the task-prose shortcut.",
                "- RULE TABLE LEDGER LOCK: infer source-field, output-field, and format-pattern roles from the public rule-table headers and row values; record the binding before dropping source fields.",
                "- RULE TABLE LEDGER LOCK: infer sort-field, direction, and precedence roles from public headers, then build keys/directions in rule-table row order; do not assume a fixed rule-table schema.",
            ]
        )
    if "csv_rule_bound_input_usage_projection" in selected or "csv_unreferenced_input_payload_lock" in selected:
        lines.extend(
            [
                "- INPUT USAGE LOCK: before final_script, self_checks must include an input usage ledger for every input file: public rule/output column/use, or explicitly unused.",
                "- INPUT USAGE LOCK: do not merge or project payload columns from an input merely because it is present or shares keys; a public rule, requested output column, or explicit merge-all instruction must justify payload use.",
                "- INPUT USAGE LOCK: final gt.csv columns must trace to referenced inputs or public derivation rules; unreferenced input payload columns are invalid.",
            ]
        )
    if "csv_literal_vs_contains_transform_scope" in selected:
        lines.extend(
            [
                "- LITERAL TRANSFORM LOCK: classify every public mapping as exact literal, contains-substring, or explicit variants before coding it.",
                "- LITERAL TRANSFORM LOCK: apply contains logic only to rules that say contains/variants; for a single listed literal such as a typo spelling, match exactly and do not add unmentioned synonym/spelling branches.",
                "- LITERAL TRANSFORM LOCK: preserve source values that are not covered by a public mapping rule.",
            ]
        )
    return lines


def _initial_memory_packet_and_text(payload: dict[str, Any]) -> tuple[dict[str, Any], list[Any], list[Any], list[dict[str, Any]]]:
    compact_memory = payload.get("runtime_memory_summary") if isinstance(payload.get("runtime_memory_summary"), dict) else {}
    if compact_memory:
        packet = compact_memory.get("initial_prompt_lesson_packet")
        return (
            packet if isinstance(packet, dict) else {},
            list(compact_memory.get("first_pass_lessons") or []),
            list(compact_memory.get("first_pass_preflight") or []),
            [
                item
                for item in list(compact_memory.get("first_pass_lesson_details") or [])
                if isinstance(item, dict)
            ],
        )
    replay = payload.get("experience_replay") if isinstance(payload.get("experience_replay"), dict) else {}
    lesson_context = replay.get("lesson_bank_context") if isinstance(replay.get("lesson_bank_context"), dict) else {}
    packet = lesson_context.get("initial_prompt_lesson_packet")
    return (
        packet if isinstance(packet, dict) else {},
        list(replay.get("lessons") or []),
        list(replay.get("preflight_checklist") or []),
        _initial_lesson_details_from_context(lesson_context),
    )


def _compact_prompt_payload(payload: dict[str, Any]) -> dict[str, Any]:
    compact: dict[str, Any] = {
        "task_objective": payload.get("task_objective") or "",
        "input_inventory": _compact_workspace_manifest(payload.get("workspace_manifest")),
        "data_profile": _compact_data_profile(payload.get("data_profiling")),
        "output_artifact_contract": _compact_output_artifact_contract(
            payload.get("output_artifact_contract")
        ),
    }
    workbook_contract = payload.get("workbook_task_contract")
    if isinstance(workbook_contract, dict) and workbook_contract:
        compact["workbook_task_contract"] = _compact_json(workbook_contract, max_chars=2000)
    repair_context = payload.get("repair_context")
    if isinstance(repair_context, dict) and repair_context:
        compact["repair_context"] = _compact_json(repair_context, max_chars=3500)
    return compact


def _initial_lesson_details_from_context(lesson_context: dict[str, Any]) -> list[dict[str, Any]]:
    selected = lesson_context.get("selected_lessons") if isinstance(lesson_context, dict) else []
    details: list[dict[str, Any]] = []
    for item in selected or []:
        if not isinstance(item, dict):
            continue
        prompt_lessons = [str(text).strip() for text in item.get("prompt_lessons") or [] if str(text).strip()]
        preflight_checks = [str(text).strip() for text in item.get("preflight_checks") or [] if str(text).strip()]
        if not prompt_lessons and not preflight_checks:
            continue
        details.append(
            {
                "lesson_id": str(item.get("lesson_id") or ""),
                "prompt_lessons": prompt_lessons[:3],
                "preflight_checks": preflight_checks[:2],
            }
        )
    return details[:4]


def _legacy_compact_repair_context_for_prompt(value: Any) -> dict[str, Any]:
    """Keep repair prompts focused on the active public blocker and prior code."""

    if not isinstance(value, dict):
        return {}
    semantic_review = value.get("semantic_risk_review") if isinstance(value.get("semantic_risk_review"), dict) else {}
    semantic_report = (
        semantic_review.get("semantic_risk_report") if isinstance(semantic_review.get("semantic_risk_report"), dict) else {}
    )
    reflection = value.get("reflection_review") if isinstance(value.get("reflection_review"), dict) else {}
    repair_memory = value.get("repair_memory_preview") if isinstance(value.get("repair_memory_preview"), dict) else {}
    recall = repair_memory.get("lesson_recall_decision") if isinstance(repair_memory.get("lesson_recall_decision"), dict) else {}
    public_feedback = value.get("public_feedback") if isinstance(value.get("public_feedback"), dict) else {}
    failure_codes: list[dict[str, Any]] = []
    for item in public_feedback.get("failure_codes") or []:
        if isinstance(item, dict):
            failure_codes.append(
                {
                    "source": item.get("source") or "",
                    "code": item.get("code") or "",
                    "message": str(item.get("message") or "")[:300],
                    "repair_scope": str(item.get("repair_scope") or "")[:120],
                    "recommendation": str(item.get("recommendation") or "")[:500],
                    "evidence": str(item.get("evidence") or "")[:500],
                }
            )
    semantic_blockers: list[dict[str, Any]] = []
    for item in semantic_report.get("blocking_issues") or []:
        if isinstance(item, dict):
            semantic_blockers.append(
                {
                    "code": item.get("code") or "",
                    "message": str(item.get("message") or "")[:500],
                    "repair_scope": item.get("repair_scope") or item.get("scope") or "",
                }
            )
    bounded_plan = reflection.get("bounded_repair_plan") if isinstance(reflection.get("bounded_repair_plan"), dict) else {}
    previous_payload = value.get("previous_payload") if isinstance(value.get("previous_payload"), dict) else {}
    refinement_plan = value.get("refinement_plan") if isinstance(value.get("refinement_plan"), dict) else {}
    plan_conformance = (
        value.get("tabular_optimizer_plan_conformance")
        if isinstance(value.get("tabular_optimizer_plan_conformance"), dict)
        else {}
    )
    return {
        "schema_version": "dataflow.sdk_compact_repair_context.v1",
        "execution_error": str(value.get("execution_error") or "")[:1800],
        "failure_trace": value.get("failure_trace") if isinstance(value.get("failure_trace"), dict) else {},
        "refinement_plan": refinement_plan,
        "failure_codes": failure_codes[:8],
        "repair_target": value.get("repair_target") if isinstance(value.get("repair_target"), dict) else {},
        "semantic_gate": {
            "valid": semantic_report.get("valid", True),
            "blocking_issues": semantic_blockers[:8],
        },
        "tabular_optimizer_plan_conformance": {
            "valid": plan_conformance.get("valid", True),
            "issues": list(plan_conformance.get("issues") or [])[:6],
            "advisories": list(plan_conformance.get("advisories") or [])[:4],
            "required_operations": list(plan_conformance.get("required_operations") or []),
            "model_plan_operations": list(plan_conformance.get("model_plan_operations") or []),
            "observed_script_operations": list(plan_conformance.get("observed_script_operations") or [])[:24],
        },
        "reflection": {
            "failure_families": list(reflection.get("failure_families") or [])[:8],
            "stop_reasons": list(reflection.get("stop_reasons") or [])[:8],
            "repair_allowed": bounded_plan.get("repair_allowed"),
            "repair_scopes": list(bounded_plan.get("repair_scopes") or [])[:8],
            "strategy": bounded_plan.get("strategy") or "",
            "preserve_passing_checks": bounded_plan.get("preserve_passing_checks"),
        },
        "lesson_recall": {
            "decision": recall.get("decision") or "",
            "apply_now_ids": list(recall.get("apply_now_ids") or [])[:4],
            "minimal_applicable_lesson_ids": list(recall.get("minimal_applicable_lesson_ids") or [])[:4],
            "blocked_ids": list(recall.get("blocked_ids") or [])[:8],
            "precision_policy": list(recall.get("precision_policy") or [])[:4],
        },
        "previous_payload": {
            "payload_summary": str(previous_payload.get("payload_summary") or "")[:800],
        },
        "previous_code_excerpt": str(value.get("previous_code_excerpt") or "")[:12000],
        "runtime_boundary": [
            "repair context is public-only and compacted to active blockers",
            "do not use gold/evaluator/expected values/task-id fallback",
            "repair only inside listed scopes and preserve already-passing behavior",
        ],
    }


def _compact_repair_context_for_prompt(value: Any) -> dict[str, Any]:
    """Expose only centrally authorized evidence to a repair session."""

    if not isinstance(value, dict):
        return {}

    def _public_fragment(fragment: Any, *, depth: int = 0) -> Any:
        """Remove runtime identities from nested evidence before prompt use."""

        if depth > 5:
            return None
        if isinstance(fragment, dict):
            result: dict[str, Any] = {}
            for key, item in fragment.items():
                lowered = str(key).casefold()
                if any(
                    token in lowered
                    for token in (
                        "sha256",
                        "hash",
                        "manifest",
                        "probe_dir",
                        "workspace_path",
                        "absolute_path",
                    )
                ):
                    continue
                result[str(key)] = _public_fragment(item, depth=depth + 1)
            return result
        if isinstance(fragment, (list, tuple)):
            return [_public_fragment(item, depth=depth + 1) for item in list(fragment)[:40]]
        return fragment

    feedback = value.get("public_feedback")
    failures = feedback.get("failure_codes") if isinstance(feedback, dict) else []
    compact_failures: list[dict[str, Any]] = []
    for item in failures or []:
        if not isinstance(item, dict):
            continue
        if item.get("runtime_disposition") not in {"repair", "hard_block"}:
            continue
        compact_failures.append(
            {
                "source": str(item.get("source") or ""),
                "code": str(item.get("code") or ""),
                "runtime_disposition": str(item.get("runtime_disposition") or ""),
                "message": str(item.get("message") or "")[:600],
                "repair_scope": str(item.get("repair_scope") or "")[:160],
                "evidence": (
                    _public_fragment(item.get("evidence"))
                    if isinstance(item.get("evidence"), dict)
                    else {}
                ),
            }
        )
    graph_validation = (
        value.get("operation_graph_validation")
        if isinstance(value.get("operation_graph_validation"), dict)
        else {}
    )
    formula_validation = (
        value.get("formula_validation")
        if isinstance(value.get("formula_validation"), dict)
        else {}
    )
    workbook_artifact_diff = (
        value.get("workbook_artifact_diff")
        if isinstance(value.get("workbook_artifact_diff"), dict)
        else {}
    )
    previous_candidate = (
        value.get("previous_candidate")
        if isinstance(value.get("previous_candidate"), dict)
        else {}
    )
    # Hashes, absolute paths and manifest identities are useful for the private
    # audit trail but are not evidence about the workbook.  Older repair
    # packets may still carry those keys, so project the public portion by an
    # allow-list instead of trusting the packet's historical shape.
    raw_public_evidence = (
        value.get("public_evidence")
        if isinstance(value.get("public_evidence"), dict)
        else {}
    )
    public_evidence: dict[str, Any] = {}
    for key in (
        "workbook_task_contract_present",
        "data_profile_schema_version",
        "observation_schema_version",
        "available_workbook_facts",
    ):
        if key not in raw_public_evidence:
            continue
        public_evidence[key] = _public_fragment(raw_public_evidence[key])
    return {
        "schema_version": "dataflow.processing.compact_evidence_repair_context.v1",
        "execution_error": str(value.get("execution_error") or "")[:2400],
        "failure_trace": (
            _public_fragment(value.get("failure_trace"))
            if isinstance(value.get("failure_trace"), dict)
            else {}
        ),
        "authorized_failures": compact_failures[:12],
        "repair_target": (
            _public_fragment(value.get("repair_target"))
            if isinstance(value.get("repair_target"), dict)
            else {}
        ),
        "operation_graph_validation": {
            "structurally_valid": graph_validation.get("structurally_valid"),
            "grounded": graph_validation.get("grounded"),
            "issues": _public_fragment(list(graph_validation.get("issues") or [])[:8]),
        },
        "formula_validation": {
            "hard_issues": _public_fragment(list(formula_validation.get("hard_issues") or [])[:8]),
            "repair_issues": _public_fragment(list(formula_validation.get("repair_issues") or [])[:8]),
        },
        "workbook_artifact_diff": {
            "hard_issues": _public_fragment(list(workbook_artifact_diff.get("hard_issues") or [])[:8]),
            "repair_issues": _public_fragment(list(workbook_artifact_diff.get("repair_issues") or [])[:8]),
        },
        "public_evidence": public_evidence,
        "previous_candidate": {
            "attempt_index": previous_candidate.get("attempt_index"),
            "payload_summary": str(previous_candidate.get("payload_summary") or "")[:800],
            "accepted_for_runtime": previous_candidate.get("accepted_for_runtime"),
            "previous_code_excerpt": str(value.get("previous_code_excerpt") or "")[:16000],
        },
        "policy": _public_fragment(list(value.get("policy") or [])[:8]),
    }


def _compact_workspace_manifest(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    items: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        items.append(
            {
                "input_index": item.get("input_index"),
                "local_name": item.get("local_name") or Path(str(item.get("workspace_path") or "")).name,
                **(
                    {"source_name": item.get("source_name")}
                    if item.get("source_name")
                    and item.get("source_name") != item.get("local_name")
                    else {}
                ),
                "suffix": item.get("suffix") or Path(str(item.get("local_name") or "")).suffix,
                **(
                    {"sheet_role_policy": item.get("sheet_role_policy")}
                    if isinstance(item.get("sheet_role_policy"), dict)
                    and item.get("sheet_role_policy", {}).get("applied")
                    else {}
                ),
            }
        )
    return items


def _compact_data_profile(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    profiles = value.get("inputs")
    if not isinstance(profiles, list):
        return {
            "schema_version": value.get("schema_version"),
            "inputs": [],
        }
    compact_inputs: list[dict[str, Any]] = []
    for profile in profiles:
        if not isinstance(profile, dict):
            continue
        workbook_profile = _compact_workbook_profile(profile)
        columns = [str(column) for column in profile.get("columns") or []]
        dtypes = profile.get("dtypes") if isinstance(profile.get("dtypes"), dict) else {}
        null_counts = profile.get("null_counts") if isinstance(profile.get("null_counts"), dict) else {}
        unique_counts = profile.get("unique_counts") if isinstance(profile.get("unique_counts"), dict) else {}
        column_profiles = profile.get("column_profiles") if isinstance(profile.get("column_profiles"), list) else []
        compact_column_profiles = []
        for item in column_profiles[:80]:
            if not isinstance(item, dict):
                continue
            compact_column_profiles.append(
                {
                    "name": item.get("name"),
                    "dtype": item.get("physical_dtype"),
                    "null": item.get("null_count"),
                    "blank": item.get("blank_string_count"),
                    "distinct": item.get("distinct_count"),
                    "uniqueness": item.get("uniqueness_ratio"),
                    "duplicate_factor": item.get("duplicate_factor"),
                    "key_likelihood": item.get("key_likelihood"),
                    "parseability": item.get("parseability"),
                    "numeric_summary": item.get("numeric_summary"),
                    "string_summary": item.get("string_summary"),
                    "top_values": list(item.get("top_values") or [])[:3],
                }
            )
        compact_inputs.append(
            {
                "name": Path(str(profile.get("path") or "")).name,
                "input_name": profile.get("input_name"),
                "shape": profile.get("shape"),
                "memory_usage_bytes": profile.get("memory_usage_bytes"),
                "duplicate_row_count": profile.get("duplicate_row_count"),
                "columns": columns,
                "dtypes": (
                    {}
                    if compact_column_profiles
                    else {column: dtypes.get(column) for column in columns[:80] if column in dtypes}
                ),
                "head": _compact_rows(profile.get("head"), max_rows=2, max_cols=24),
                **({"raw_head": _compact_rows(profile["raw_head"], max_rows=2, max_cols=24),
                    "parse_policy": profile.get("parse_policy", {})}
                   if "raw_head" in profile else {}),
                **({"raw_columns": list(profile["raw_columns"])[:24],
                    "raw_rows": [[_compact_cell(value) for value in row[:24]]
                                 for row in profile.get("raw_rows", [])[:2]],
                    "raw_sample_truncated": len(profile["raw_columns"]) > 24 or len(profile.get("raw_rows", [])) > 2}
                   if "raw_columns" in profile else {}),
                **({"read_error": _compact_cell(profile["read_error"]), "status": "read_failed"}
                   if profile.get("read_error") else {}),
                "nonzero_null_counts": {
                    str(column): int(count)
                    for column, count in (null_counts or {}).items()
                    if _safe_int(count) > 0
                },
                "unique_counts": (
                    {}
                    if compact_column_profiles
                    else {
                        str(column): _safe_int(unique_counts.get(column))
                        for column in columns[:80]
                        if column in unique_counts
                    }
                ),
                "column_profiles": compact_column_profiles,
                "compound_key_profiles": list(profile.get("compound_key_profiles") or [])[:12],
                **({"workbook_profile": workbook_profile} if workbook_profile else {}),
            }
        )
    return {
        "schema_version": value.get("schema_version"),
        "inputs": compact_inputs,
    }


def _compact_workbook_profile(profile: dict[str, Any]) -> dict[str, Any]:
    schema_version = profile.get("schema_version")
    if schema_version not in {
        "dataflow.sdk_public_workbook_profile.v1",
        "dataflow.sdk_public_workbook_profile.v2",
    }:
        return {}
    if profile.get("read_error"):
        return {
            "schema_version": profile.get("schema_version"),
            "read_error": _compact_cell(profile.get("read_error")),
            "profile_policy": profile.get("profile_policy") or {},
        }
    # The raw profile remains available to runtime diagnostics, but the model's
    # initial view is deliberately just a workbook index.  Formula frontiers,
    # outliers, style bands and task-label matches are useful *after* a model
    # asks a concrete inspection question; presenting them up front biases an
    # open-ended audit toward editing every highlighted anomaly.
    sheet_catalog = [
        _model_visible_catalog_sheet(sheet)
        for sheet in profile.get("sheet_catalog") or []
        if isinstance(sheet, dict)
    ]
    raw_profile_policy = (
        profile.get("profile_policy")
        if isinstance(profile.get("profile_policy"), dict)
        else {}
    )
    profile_policy = {
        "source": raw_profile_policy.get("source") or "public_workbook_only",
        "search_hints_are_binding": False,
        # This projection contains inventory, not complete cell-level facts.
        "sheet_catalog_is_complete": (
            isinstance(profile.get("sheet_count"), int)
            and len(sheet_catalog) == profile["sheet_count"]
            and len({sheet.get("sheet") for sheet in sheet_catalog}) == len(sheet_catalog)
            and all(isinstance(sheet.get("sheet"), str) for sheet in sheet_catalog)
        ),
        "catalog_contents": "sheet_inventory_not_cell_facts",
        **(
            {"streaming_large_workbook_profile": True}
            if raw_profile_policy.get("streaming_large_workbook_profile")
            else {}
        ),
        **(
            {
                "styled_blank_cells_materialized": bool(
                    raw_profile_policy.get("styled_blank_cells_materialized")
                )
            }
            if "styled_blank_cells_materialized" in raw_profile_policy
            else {}
        ),
    }
    return {
        "schema_version": schema_version,
        "workbook_type": profile.get("workbook_type"),
        "sheet_count": profile.get("sheet_count"),
        "active_sheet": profile.get("active_sheet"),
        "sheet_catalog": sheet_catalog,
        "task_mentioned_sheets": profile.get("task_mentioned_sheets") or [],
        "omitted_detail_profile_count": profile.get("omitted_sheet_count") or 0,
        "workbook_named_ranges": profile.get("workbook_named_ranges") or [],
        "profile_policy": profile_policy,
        "sheet_role_policy": profile.get("sheet_role_policy") or {},
    }


def _model_visible_catalog_sheet(sheet: dict[str, Any]) -> dict[str, Any]:
    """Project one sheet to objective inventory facts only."""

    allowed = (
        "sheet_index",
        "sheet",
        "state",
        "dimension",
        "used_range",
        "nonempty_cells",
        "formula_cells",
        "task_sheet_mentioned",
        "structure_scan",
    )
    return {key: sheet.get(key) for key in allowed if key in sheet}


def _model_visible_workbook_sheet(sheet: dict[str, Any]) -> dict[str, Any]:
    """Reframe heuristic target candidates as non-authoritative search hints.

    The profiler and legacy shadow compiler retain their internal field names.
    Only the model-facing projection changes, so a useful locator cannot be
    mistaken for a write contract or runtime permission.
    """

    visible = dict(sheet)
    search_regions: list[dict[str, Any]] = []
    for region in visible.pop("candidate_target_regions", []) or []:
        if not isinstance(region, dict):
            continue
        search_regions.append(
            {
                **region,
                "authority": "advisory",
                "purpose": "inspection_hint_not_write_permission",
            }
        )
    if search_regions:
        visible["search_regions"] = search_regions

    anchors: list[dict[str, Any]] = []
    for anchor in visible.get("task_label_anchors") or []:
        if not isinstance(anchor, dict):
            continue
        public_anchor = dict(anchor)
        ranges = list(public_anchor.pop("candidate_write_ranges", []) or [])
        evidence = [
            (
                "search_range_from_public_style_band"
                if str(item) == "candidate_write_range_from_public_style_band"
                else item
            )
            for item in public_anchor.get("evidence") or []
        ]
        if evidence:
            public_anchor["evidence"] = evidence
        if ranges:
            public_anchor.update(
                {
                    "search_ranges": ranges,
                    "search_range_authority": "advisory",
                    "search_range_purpose": "inspect_before_selecting_a_write_scope",
                }
            )
        anchors.append(public_anchor)
    visible["task_label_anchors"] = anchors
    return visible


def _compact_rows(value: Any, *, max_rows: int, max_cols: int) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    rows: list[dict[str, Any]] = []
    for row in value[:max_rows]:
        if not isinstance(row, dict):
            continue
        compact_row: dict[str, Any] = {}
        for index, (key, cell) in enumerate(row.items()):
            if index >= max_cols:
                break
            compact_row[str(key)] = _compact_cell(cell)
        rows.append(compact_row)
    return rows


def _compact_cell(value: Any) -> Any:
    if value is None or isinstance(value, (int, float, bool)):
        return value
    text = str(value)
    return text if len(text) <= 80 else text[:77] + "..."


def _compact_experience_replay(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    compaction = value.get("replay_compaction") if isinstance(value.get("replay_compaction"), dict) else {}
    control = value.get("sdk_control_plan") if isinstance(value.get("sdk_control_plan"), dict) else {}
    recall = value.get("lesson_recall_decision") if isinstance(value.get("lesson_recall_decision"), dict) else {}
    lesson_context = value.get("lesson_bank_context") if isinstance(value.get("lesson_bank_context"), dict) else {}
    principles = value.get("internalized_principles") if isinstance(value.get("internalized_principles"), dict) else {}
    skills = value.get("skill_context") if isinstance(value.get("skill_context"), dict) else {}
    principle_ids = [
        str(item.get("id") or "")
        for item in principles.get("principles") or []
        if isinstance(item, dict) and str(item.get("id") or "").strip()
    ]
    skill_ids = [
        str(item.get("skill_id") or "")
        for item in skills.get("selected_skills") or []
        if isinstance(item, dict) and item.get("eligible") and str(item.get("skill_id") or "").strip()
    ]
    lesson_ids = [
        str(item.get("lesson_id") or "")
        for item in lesson_context.get("selected_lessons") or []
        if isinstance(item, dict) and item.get("eligible") and str(item.get("lesson_id") or "").strip()
    ]
    return {
        "family": value.get("family") or "",
        "detected_features": list(value.get("detected_features") or [])[:20],
        "emitted_total_chars": compaction.get("emitted_total_chars", 0),
        "internalized_principle_ids": principle_ids,
        "selected_skill_ids": skill_ids,
        # Candidate IDs remain auditable metadata. Lesson prose is still gated below.
        "candidate_lesson_ids": lesson_ids,
        "initial_prompt_lesson_packet": lesson_context.get("initial_prompt_lesson_packet") or {},
        "first_pass_lesson_details": _initial_lesson_details_from_context(lesson_context),
        "first_pass_lessons": list(value.get("lessons") or [])[:6],
        "first_pass_preflight": list(value.get("preflight_checklist") or [])[:6],
        "required_subagents": list(control.get("required_subagents") or [])[:8],
        "finalizer_gates": list(control.get("finalizer_gates") or [])[:8],
        "repair_scopes": list(control.get("repair_scopes") or [])[:8],
        "lesson_apply_now_ids": list(recall.get("apply_now_ids") or [])[:8],
        "lesson_observe_only_ids": list(recall.get("observe_only_ids") or [])[:8],
    }


def _compact_output_artifact_contract(value: Any) -> dict[str, Any]:
    """Keep the caller-owned delivery contract small and non-inferential."""

    if not isinstance(value, dict):
        return {}
    return {
        key: value.get(key)
        for key in (
            "schema_version",
            "authority",
            "kind",
            "modality",
            "preferred_name",
            "preferred_modality",
            "required_names",
            "minimum_count",
            "accepted_extensions",
            "filename_policy",
        )
        if value.get(key) not in (None, "", [], {})
    }


def _public_execution_contract(
    workspace_manifest: Any,
    output_artifact_contract: Any,
) -> dict[str, Any]:
    """Build the small executable file contract shown to the model.

    The static prompt used to contain ``EXACT_LOCAL_NAME`` and asked the model
    to replace it manually.  The names are already public task metadata, so a
    concrete example is safer and avoids a second path convention.
    """

    inventory = _compact_workspace_manifest(workspace_manifest)
    names = [
        str(item.get("local_name") or "").strip()
        for item in inventory
        if str(item.get("local_name") or "").strip()
    ]
    contract = _compact_output_artifact_contract(output_artifact_contract)
    required = [
        str(item) for item in contract.get("required_names") or []
        if str(item).strip()
    ]
    preferred = str(contract.get("preferred_name") or "").strip()
    output_name = required[0] if len(required) == 1 else preferred
    workbook_names = [
        name for name in names
        if Path(name).suffix.casefold() in {".xlsx", ".xlsm", ".xls"}
    ]
    python_examples: list[str] = []
    if len(names) == 1 and output_name:
        input_name = names[0]
        suffix = Path(input_name).suffix.casefold()
        output_suffix = Path(output_name).suffix.casefold()
        if suffix in {".csv", ".tsv"} and output_suffix in {".csv", ".tsv", ".xlsx"}:
            separator = "," if suffix == ".csv" else "\t"
            if output_suffix == ".xlsx":
                writer = f"frame.to_excel(outputs / {output_name!r}, index=False)"
            else:
                output_separator = "," if output_suffix == ".csv" else "\t"
                writer = f"frame.to_csv(outputs / {output_name!r}, sep={output_separator!r}, index=False)"
            python_examples.append(
                "from tableflow_task import inputs, outputs\n"
                "import pandas as pd\n"
                f"frame = pd.read_csv(inputs[{input_name!r}], sep={separator!r})\n"
                "# Apply the requested transformation before saving.\n"
                + writer
            )
        elif suffix in {".xlsx", ".xlsm"} and output_suffix == suffix:
            macro_option = ", keep_vba=True" if suffix == ".xlsm" else ""
            python_examples.append(
                "from tableflow_task import inputs, outputs\n"
                "from openpyxl import load_workbook\n"
                f"workbook = load_workbook(inputs[{input_name!r}], data_only=False{macro_option})\n"
                "# Edit only task-authorized cells. openpyxl preserves supported structures,\n"
                "# not every Excel object, and does not recalculate formulas.\n"
                f"workbook.save(outputs / {output_name!r})\n"
                "workbook.close()"
            )
        else:
            python_examples.append(
                "from tableflow_task import inputs, outputs\n"
                f"source = inputs[{input_name!r}]\n"
                f"destination = outputs / {output_name!r}\n"
                "# Choose a reader/writer supporting both actual formats; changing a suffix is not conversion."
            )
    elif len(names) > 1:
        python_examples.append(
            "from tableflow_task import inputs, outputs\n"
            "# Select each input by an exact key from input_names; do not assume an order.\n"
            "input_paths = {name: inputs[name] for name in inputs}\n"
            "# Read/transform the explicitly selected paths, then write the required artifact under outputs."
        )
    native_examples: list[str] = []
    from ..runtime.workbook_contract import WORKBOOK_PARAMETER_CONTRACTS
    if len(workbook_names) == 1 and output_name and Path(output_name).suffix.casefold() == Path(workbook_names[0]).suffix.casefold():
        workbook_name = workbook_names[0]
        native_examples.append(
            "from tableflow_task import inputs, outputs\n"
            "from tableflow_workbook import open_workbook\n"
            f"with open_workbook(inputs[{workbook_name!r}], outputs / {output_name!r}) as w:\n"
            "    print(w.sheets())\n"
            "    # Discover sheet/range before editing; this example makes no cell edits.\n"
            "    # read returns a 2-D Value2 matrix by default, not an openpyxl object.\n"
            "    # Do not write read values back to preserve formulas; use formulas=True for formula writes."
        )
    return {
        "input_names": names,
        "inspection_examples": [
            {"path": name, "requests": [{"kind": "workbook"}]}
            for name in names[:1]
        ],
        "inspection_target": (
            "inspect_table: path selects input; candidate_id selects saved output. "
            "With candidate_id, a plain path filename aliases artifact_name in that candidate only."
        ),
        "input_access": (
            "inputs is a read-only Mapping keyed by input_names, not integer indices."
        ),
        "output_access": (
            "edit/finish: outputs / output_artifact_contract name; temporary files in scratch. "
            "Inspect cannot write a candidate."
        ),
        "python_examples": python_examples,
        "native_examples": native_examples,
        "native_contract": (
            "Optional edit/finish workbook-service methods (not openpyxl/COM): "
            + ", ".join(name for name in WORKBOOK_PARAMETER_CONTRACTS if name not in {'open', 'close'})
            + ". format supports conditional_formula rules as well as static fill. read returns a 2-D matrix; use "
            "processing_help(topic='native', name=...) for exact method signatures."
        ),
    }


def _compact_json(value: Any, *, max_chars: int) -> Any:
    text = json.dumps(value, ensure_ascii=False, default=str)
    if len(text) <= max_chars:
        return value
    return {"truncated_json_prefix": text[: max_chars - 3] + "...", "original_json_chars": len(text)}


def _safe_int(value: Any) -> int:
    try:
        return int(value)
    except Exception:
        return 0


def _build_prompt(
    *,
    task_objective: str,
    score_rule: str,
    workspace_manifest: list[dict[str, Any]],
    workbook_task_contract: dict[str, Any],
    data_profiling: dict[str, Any],
    output_artifact_contract: dict[str, Any] | None = None,
    tabular_ir: dict[str, Any] | None = None,
    optimizer_plan: dict[str, Any] | None = None,
    repair_context: dict[str, Any] | None = None,
) -> str:
    return _format_prompt_payload(
        _build_prompt_payload(
            task_objective=task_objective,
            score_rule=score_rule,
            workspace_manifest=workspace_manifest,
            workbook_task_contract=workbook_task_contract,
            data_profiling=data_profiling,
            output_artifact_contract=output_artifact_contract,
            tabular_ir=tabular_ir,
            optimizer_plan=optimizer_plan,
            repair_context=repair_context,
        )
    )


def _build_runtime_repair_prompt(repair_context: dict[str, Any] | None) -> str:
    """Build the semantic/execution repair instruction for a fresh SDK session.

    Runtime repair rounds create a new ClaudeSDKClient, so the model cannot rely
    on the previous conversation. The repair directive must be part of that
    session's first query; keeping it only as a parser-format fallback silently
    turns semantic repair into another unconstrained initial generation.
    """
    compact = _compact_repair_context_for_prompt(repair_context or {})
    return REPAIR_PROMPT_TEMPLATE.format(
        execution_error=json.dumps(compact.get("execution_error", ""), ensure_ascii=False),
        failure_trace=json.dumps(compact.get("failure_trace", {}), ensure_ascii=False, default=str),
        authorized_failures=json.dumps(
            compact.get("authorized_failures", []), ensure_ascii=False, default=str
        ),
        repair_target=json.dumps(compact.get("repair_target", {}), ensure_ascii=False, default=str),
        previous_candidate=json.dumps(
            compact.get("previous_candidate", {}),
            ensure_ascii=False,
            default=str,
        ),
        schema=PROCESSING_OUTPUT_SCHEMA,
    )


def _should_use_python_only_format_repair(parse_report: dict[str, Any], last_text: str) -> bool:
    parse_error = str(parse_report.get("parse_error") or "")
    if parse_error not in {"no_complete_final_script_payload", "empty_text"}:
        return False
    if parse_error == "empty_text":
        return True
    if parse_report.get("plan_only_json_detected"):
        return True
    text = last_text or ""
    return '"final_script"' in text or "final_script" in text or len(text) > 1500


def _build_python_only_format_repair_prompt(
    parse_report: dict[str, Any],
    *,
    strict_retry: bool = False,
    candidate_ids: tuple[str, ...] = (),
) -> str:
    public_parse_report = {
        "parse_error": parse_report.get("parse_error"),
        "plan_only_json_detected": bool(parse_report.get("plan_only_json_detected")),
        "rejected_candidates": [
            {
                key: item.get(key)
                for key in ("source", "match_index", "stage", "message", "error_type")
                if item.get(key) not in (None, "")
            }
            for item in parse_report.get("rejected_candidates") or []
            if isinstance(item, dict)
        ][:6],
    }
    plan_only_note = ""
    if parse_report.get("plan_only_json_detected"):
        plan_only_note = (
            "The rejected answer looked like plan-only JSON: it contained contract/operation-plan fields "
            "but no executable script. Do not continue that format.\n"
        )
    retry_note = ""
    if strict_retry:
        retry_note = (
            "The previous format repair still did not produce executable code. This is the final protocol repair. "
            "Any JSON, markdown prose, task_contract, or operation_plan will be rejected.\n"
        )
    if candidate_ids:
        return (
            "Your previous answer was rejected only for its completion format. Do not call tools, "
            "rerun code, reproduce a script, or change table semantics. Choose the intended already "
            "executed candidate from this list: "
            f"{json.dumps(list(candidate_ids), ensure_ascii=False)}. Return exactly one fenced JSON "
            "object with that `selected_candidate_id`, an empty `final_script`, and no prose."
        )
    return (
        "Your previous answer was rejected by the DataFlow-Table parser before execution.\n"
        f"Parser report: {json.dumps(public_parse_report, ensure_ascii=False, default=str)}\n\n"
        f"{plan_only_note}"
        f"{retry_note}"
        "This is an output-protocol repair, not a table-semantics repair.\n"
        "Use the same public task, public input evidence, and operation plan already in this SDK session.\n"
        "Do not call tools. Do not explain. Do not return task_contract, operation_plan, or JSON.\n"
        "Do not summarize the task. Do not say what you would do. Emit executable code now.\n"
        "No candidate has been executed, so return exactly one fenced Python block and nothing else:\n\n"
        "```python\n"
        "# complete runnable argparse script here\n"
        "```\n\n"
        "The script must:\n"
        "- use argparse with required --input and --output_path_dir\n"
        "- read public inputs from --input by basename such as input1.csv\n"
        "- write the required artifact under --output_path_dir, usually gt.csv for CSV tasks\n"
        "- include final projection/order and lightweight assertions\n"
        "- avoid broad semantic changes beyond completing the script you already planned\n"
    )


def _build_options(
    *,
    workspace_root: str | Path,
    cfg: SDKProcessingConfig,
    env: dict[str, str],
    settings: str | None,
    setting_sources: list[str] | None,
    operation_graph_session: OperationGraphSession | None = None,
    candidate_probe_session: CandidateProbeSession | None = None,
    activity_tracker: Any = None,
) -> ClaudeAgentOptions:
    env = _prepare_sdk_state_env(workspace_root, env)
    extra_args: dict[str, str | None] = {}
    if cfg.bare_mode:
        extra_args["bare"] = None
    surface = str(
        env.get("DF_PROCESSING_SDK_TOOL_SURFACE")
        or os.getenv("DF_PROCESSING_SDK_TOOL_SURFACE", "unified")
    ).strip().lower() or "unified"
    if surface == "core":
        default_system_prompt = CORE_R1_ORCHESTRATOR_SYSTEM
    elif _env_flag("DF_PROCESSING_SDK_ULTRA_COMPACT_PROMPT"):
        default_system_prompt = ULTRA_COMPACT_ORCHESTRATOR_SYSTEM
    else:
        default_system_prompt = SHORT_CONTEXT_ORCHESTRATOR_SYSTEM if cfg.short_context_mode else ORCHESTRATOR_SYSTEM
    system_prompt = select_orchestrator_system_prompt(default_system_prompt)
    process_cwd = str(_PROJECT_ROOT.resolve())
    # Core R1 intentionally uses one model/session and one public surface. It
    # keeps the specialist machinery available to legacy/unified runs only.
    default_agents = {} if cfg.short_context_mode or surface == "core" else build_subagents(cfg)
    agents = {} if cfg.short_context_mode or surface == "core" else select_agent_definitions(cfg, default_agents)
    thinking, max_thinking_tokens = _thinking_options(cfg)
    effective_setting_sources = [] if cfg.isolate_claude_config and setting_sources is None else setting_sources
    allowed_tools = list(cfg.allowed_tools)
    if surface == "core":
        core_names = {
            "Task",
            "mcp__table_processing__inspect_table",
            "mcp__table_processing__run_python",
            "mcp__table_processing__submit_candidate",
            "mcp__table_processing__processing_help",
            "mcp__table_processing__read_observation",
            "mcp__table_processing__recalculate_candidate",
            "mcp__table_processing__run_bash",
        }
        allowed_tools = [name for name in allowed_tools if name in core_names]
        # The default config list is legacy-compatible. Add the core entries
        # explicitly so a caller need not know an internal env switch.
        allowed_tools.extend(
            name for name in (
                "mcp__table_processing__run_python",
                "mcp__table_processing__submit_candidate",
            ) if name not in allowed_tools
        )
    if BashBackend.from_environment() is None:
        allowed_tools = [
            name
            for name in allowed_tools
            if name != "mcp__table_processing__run_bash"
        ]
    _record_model_visible(system_prompt=system_prompt, phase="options")
    return ClaudeAgentOptions(
        system_prompt=system_prompt,
        model=cfg.model_name,
        fallback_model=cfg.fallback_model,
        mcp_servers={
            "table_processing": build_processing_mcp_server(
                workspace_root,
                operation_graph_session=operation_graph_session,
                candidate_probe_session=candidate_probe_session,
                tool_surface=surface,
                activity_tracker=activity_tracker,
            )
        },
        allowed_tools=allowed_tools,
        disallowed_tools=select_disallowed_tools(cfg.disallowed_tools),
        agents=agents,
        permission_mode=cfg.permission_mode,
        max_turns=cfg.max_turns,
        max_budget_usd=cfg.max_budget_usd,
        task_budget={"total": cfg.task_budget_tokens} if cfg.task_budget_tokens else None,
        thinking=thinking,
        max_thinking_tokens=max_thinking_tokens,
        effort=cfg.effort,
        env=dict(env),
        settings=settings,
        setting_sources=effective_setting_sources,
        cwd=process_cwd,
        add_dirs=[process_cwd],
        extra_args=extra_args,
    )


def _build_prepass_options(
    *,
    workspace_root: str | Path,
    cfg: SDKProcessingConfig,
    env: dict[str, str],
    system_prompt: str,
    model_name: str | None = None,
    settings: str | None,
    setting_sources: list[str] | None,
) -> ClaudeAgentOptions:
    env = _prepare_sdk_state_env(workspace_root, env)
    extra_args: dict[str, str | None] = {}
    if cfg.bare_mode:
        extra_args["bare"] = None
    # Public profile, typed IR, and optimizer plan are already in the prepass
    # prompt. Repeating MCP inspection here multiplies Bun processes under a
    # batch run and can make a specialist spend its whole budget re-profiling.
    # Keep the old tool-enabled behavior available for targeted diagnostics.
    surface = str(
        env.get("DF_PROCESSING_SDK_TOOL_SURFACE")
        or os.getenv("DF_PROCESSING_SDK_TOOL_SURFACE", "unified")
    ).strip().lower() or "unified"
    allowed_tools = (
        [tool for tool in cfg.allowed_tools if tool != "Task"]
        if _env_flag("DF_PROCESSING_SDK_PREPASS_TOOLS")
        else []
    )
    if surface == "core":
        allowed_tools = [
            tool for tool in allowed_tools
            if tool in {
                "mcp__table_processing__inspect_table",
                "mcp__table_processing__processing_help",
                "mcp__table_processing__read_observation",
            }
        ]
    if BashBackend.from_environment() is None:
        allowed_tools = [
            name
            for name in allowed_tools
            if name != "mcp__table_processing__run_bash"
        ]
    process_cwd = str(_PROJECT_ROOT.resolve())
    thinking, max_thinking_tokens = _thinking_options(cfg)
    effective_setting_sources = [] if cfg.isolate_claude_config and setting_sources is None else setting_sources
    return ClaudeAgentOptions(
        system_prompt=system_prompt,
        model=model_name or cfg.model_name,
        fallback_model=cfg.fallback_model,
        mcp_servers={"table_processing": build_processing_mcp_server(workspace_root, tool_surface=surface)},
        allowed_tools=allowed_tools,
        disallowed_tools=select_disallowed_tools(cfg.disallowed_tools),
        agents={},
        permission_mode=cfg.permission_mode,
        max_turns=max(2, cfg.subagent_max_turns),
        max_budget_usd=cfg.max_budget_usd,
        task_budget={"total": cfg.task_budget_tokens} if cfg.task_budget_tokens else None,
        thinking=thinking,
        max_thinking_tokens=max_thinking_tokens,
        effort=cfg.effort,
        env=dict(env),
        settings=settings,
        setting_sources=effective_setting_sources,
        cwd=process_cwd,
        add_dirs=[process_cwd],
        extra_args=extra_args,
)


def _thinking_options(cfg: SDKProcessingConfig) -> tuple[dict[str, Any], int]:
    if not cfg.thinking_enabled:
        return {"type": "disabled"}, 0
    budget = cfg.max_thinking_tokens
    if budget <= 0:
        effort = str(cfg.effort or "").lower()
        budget = {
            "low": 2048,
            "medium": 4096,
            "high": 8192,
            "xhigh": 12000,
            "max": 16000,
        }.get(effort, 8192)
    return {"type": "enabled", "budget_tokens": budget, "display": "omitted"}, budget


def _env_flag(name: str) -> bool:
    return str(os.getenv(name, "")).strip().lower() in {"1", "true", "yes", "on"}


def _candidate_probe_root(workspace_path: Path, session_id: str | None = None) -> Path:
    """Return the durable, task-local root shared by all physical entries.

    A random root made a cleanup gate disappear whenever the outer runner was
    reconstructed after a provider interruption.  The workspace is already a
    task-local boundary in the processing runtime, so its normalized absolute
    identity is the stable key.  An explicit session id remains supported for
    callers that intentionally partition a workspace.  This token is private
    filesystem bookkeeping; it is never included in a model prompt or public
    artifact receipt.
    """

    if session_id:
        token = str(session_id).replace("-", "")[:12]
    else:
        normalized = str(workspace_path.resolve()).replace("\\", "/").casefold()
        token = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:12]
    return workspace_path.parent / ".p" / token


def _record_candidate_probe_usage(
    artifacts: SDKProcessingArtifacts,
    session: CandidateProbeSession | None,
) -> None:
    if session is None:
        return
    artifacts.candidate_probe_report = session.report()
    stop_result = getattr(session, "_submission_stop_result", None)
    if isinstance(stop_result, dict):
        artifacts.candidate_probe_report["submission_stop_control"] = dict(stop_result)
    artifacts.execution_gate = dict(session.execution_gate)
    if any(
        item.get("candidate_probe_usage") is not None
        for item in artifacts.transcript
        if isinstance(item, dict)
    ):
        return
    artifacts.transcript.append(
        {
            "role": "runtime",
            "text": "candidate probe task-budget usage",
            "candidate_probe_usage": {
                "executions": len(session.executions),
                "max_executions": session.max_executions,
                "remaining_executions": session.remaining_executions,
            },
            "candidate_probe_report": artifacts.candidate_probe_report,
        }
    )


def _attach_candidate_probe_validation(
    payload: SDKProcessingPayload,
    session: CandidateProbeSession | None,
) -> dict[str, Any]:
    if session is None:
        validation = {
            "schema_version": "dataflow.processing.candidate_probe_validation.v1",
            "probe_used": False,
            "execution_verified": False,
            "reason": "candidate_probe_disabled",
            "remaining_executions": 0,
        }
    elif str(payload.selected_candidate_id or "").strip() and not str(
        payload.final_script or ""
    ).strip():
        # Candidate publication is a selection action, so validate the exact
        # selected record.  Hashing an empty final_script would otherwise lose
        # the selected candidate's own failure facts and could attach a later
        # candidate's receipt to this completion.
        validation = session.validation_for_candidate(
            str(payload.selected_candidate_id or "").strip()
        )
    else:
        validation = session.validation_for_script(payload.final_script)
    payload.candidate_probe_validation = validation
    return validation


def _candidate_probe_confirmation_prompt(
    validation: dict[str, Any],
    session: CandidateProbeSession,
) -> str:
    """Backward-compatible name for the compact objective repair prompt."""

    return _objective_candidate_repair_prompt(validation, session)

def _atomically_select_best_observed_candidate(
    payload: SDKProcessingPayload,
    session: CandidateProbeSession,
    artifacts: SDKProcessingArtifacts,
    *,
    recovery_trigger: str,
) -> SDKProcessingPayload:
    """Recover only when the model did not produce a usable completion."""

    if session is not None:
        session.configure_task_contract(payload.task_contract)
    validation = _attach_candidate_probe_validation(payload, session)
    selected = session.best_available_candidate()
    if selected is None:
        return payload
    candidate_id, script, selection_reason = selected
    if validation.get("matched_candidate_id") == candidate_id:
        return payload
    rejected_sha256 = validation.get("script_sha256")
    submission = session.candidate_submission(candidate_id)
    if submission.get("valid"):
        # A recoverable, fully verified candidate can be published without a
        # second execution.  Runtime recovery is still kept distinct from
        # model intent in the audit action.
        payload.final_script = ""
        payload.selected_candidate_id = candidate_id
        session.record_recovery_selection(candidate_id)
        selected_validation = session.validation_for_candidate(candidate_id)
        payload.candidate_probe_validation = selected_validation
        artifacts.candidate_submission = dict(submission)
        artifacts.completion_action = SDKCompletionAction(
            kind="publish_candidate",
            selection_origin="recovery",
            candidate_id=candidate_id,
            script_path=str(submission.get("script_path") or ""),
            artifact_refs=tuple(
                str(item.get("name") or "")
                for item in submission.get("artifact_refs") or []
                if isinstance(item, dict) and item.get("name")
            ),
            execution_evidence_ref=str(submission.get("execution_evidence_ref") or candidate_id),
        )
    else:
        # Old/incomplete records may contain a readable artifact without the
        # evidence needed for safe reuse.  They are never relabeled as a
        # selected candidate; a fresh explicit script execution is the only
        # compatible recovery path.
        payload.final_script = script
        payload.selected_candidate_id = ""
        selected_validation = _attach_candidate_probe_validation(payload, session)
        artifacts.completion_action = SDKCompletionAction(
            kind="execute_script",
            selection_origin="recovery",
            reason=str(submission.get("reason") or "candidate_evidence_missing"),
        )
    artifacts.transcript.append(
        {
            "role": "runtime",
            "text": (
                "recovered an incomplete model session with an objectively ranked candidate"
                if submission.get("valid")
                else "recovered an incomplete model session with a script requiring fresh execution"
            ),
            "selected_candidate_id": candidate_id,
            "selection_reason": selection_reason,
            "recovery_trigger": recovery_trigger,
            "rejected_script_sha256": rejected_sha256,
            "selected_script_sha256": selected_validation.get("script_sha256"),
        }
    )
    return payload


def _result_ended_without_completion(result: ResultMessage | None) -> bool:
    """Recognize SDK termination states where another format turn cannot help."""

    if result is None:
        return False
    markers = {
        str(getattr(result, "terminal_reason", None) or "").casefold(),
        str(getattr(result, "subtype", None) or "").casefold(),
        str(getattr(result, "stop_reason", None) or "").casefold(),
    }
    return bool(
        markers
        & {
            "max_turns",
            "error_max_turns",
            "max_budget_usd",
            "error_max_budget_usd",
            "aborted_streaming",
            "aborted_tools",
            "interrupted",
        }
    )


def _stop_incomplete_result(result, artifacts, session) -> None:
    """One terminal boundary for initial, repair and confirmation responses."""
    if not _result_ended_without_completion(result):
        return
    markers = {str(getattr(result, key, "") or "").casefold()
               for key in ("terminal_reason", "subtype", "stop_reason")}
    reason = next((marker for marker in (
        "max_turns", "error_max_turns", "max_budget_usd", "error_max_budget_usd",
        "aborted_tools", "aborted_streaming", "interrupted",
    ) if marker in markers), "sdk_session_incomplete")
    limited = reason in {"max_turns", "error_max_turns", "max_budget_usd", "error_max_budget_usd"}
    _record_candidate_probe_usage(artifacts, session)
    from ..runtime.execution_events import make_execution_event
    event = make_execution_event(
        stage="model_session", code=reason, state="interrupted",
        origin="none" if limited else "unknown", model_actionable=False,
        termination_kind="resource_limit" if limited else "interruption",
        recovery_action="none" if limited else "wait_operator",
    )
    # A known exhausted session is a task-level limit, not provider downtime.
    # No new query and no inferred submission are permitted here.
    raise ProcessingRuntimePause({
        "decision": "stop_resource_limit" if limited else "pause_diagnosis",
        "execution_event": event,
        "sdk_usage": dict(artifacts.usage),
        "transcript": list(artifacts.transcript),
        "candidate_probe_report": dict(artifacts.candidate_probe_report or {}),
    })


def _stop_provider_admission_response(text, result, artifacts) -> None:
    """Recognize the local proxy's closed budget-stop protocol, not model code.

    The CLI renders this HTTP 400 as assistant text rather than a max-budget
    ResultMessage subtype. It is not an answer-format error. Only the exact
    transport prefix, known code and terminal suffix authorize this boundary.
    Unknown HTTP errors and quoted diagnostics retain their existing routing.
    """
    details = [text]
    if result is not None:
        details.extend([getattr(result, "result", None),
                        *(getattr(result, "errors", None) or [])])
    pattern = (
        r"^API Error:\s*400\s+"
        r"(token_cost_reservation_insufficient|token_cost_limit_reached|"
        r"token_cost_accounting_incomplete|token_cost_reservation_assumption_exceeded)"
        r"; task budget stopped; do not retry\s*$"
    )
    match = next((found for detail in details if isinstance(detail, str)
                  if (found := re.fullmatch(pattern, detail.strip(), re.IGNORECASE))), None)
    if match is None:
        return
    reason = match.group(1).casefold()
    limited = reason in {"token_cost_reservation_insufficient", "token_cost_limit_reached"}
    _merge_result_usage(artifacts, result)
    session = getattr(artifacts, "_candidate_probe_session", None)
    _record_candidate_probe_usage(artifacts, session)
    from ..runtime.execution_events import make_execution_event
    event = make_execution_event(
        stage="provider_admission", code=reason, state="interrupted",
        origin="none" if limited else "harness", model_actionable=False,
        termination_kind="resource_limit" if limited else "interruption",
        recovery_action="none" if limited else "wait_operator", safe_to_retry=False,
        cause_evidence={"source": "local_proxy_budget_stop_protocol"},
    )
    artifacts.transcript.append({"role": "runtime", "text": "provider admission stopped; no answer-format repair",
                                 "execution_event": event})
    raise ProcessingRuntimePause({
        "decision": "stop_resource_limit" if limited else "pause_diagnosis",
        "execution_event": event, "sdk_usage": dict(artifacts.usage),
        "transcript": list(artifacts.transcript),
        "candidate_probe_report": dict(artifacts.candidate_probe_report or {}),
    })


def _recover_incomplete_session_candidate(
    *,
    session: CandidateProbeSession | None,
    artifacts: SDKProcessingArtifacts,
    recovery_trigger: str,
) -> SDKProcessingPayload | None:
    """Return a recovery payload only when a session has no usable completion."""

    if session is None or not session.executions:
        return None
    # A finish-mode call is a model terminal action, not generic artifact
    # recovery.  The intent is persisted before the local program starts, so a
    # provider timeout during a long tool call can be reconciled once the
    # candidate has complete execution evidence.  Never apply this branch to
    # edit candidates or a file that merely happened to be left behind.
    reconcile = getattr(session, "reconcile_terminal_intents", None)
    if callable(reconcile):
        reconciled_events = list(reconcile() or [])
        if reconciled_events:
            event = reconciled_events[-1]
            payload = _materialize_persisted_submission_event(event, artifacts)
            if payload is not None:
                artifacts.transcript.append(
                    {
                        "role": "runtime",
                        "text": "recovered an explicitly finished candidate after provider interruption",
                        "selected_candidate_id": payload.selected_candidate_id,
                        "recovery_trigger": recovery_trigger,
                        "submission_source": "run_python.finish",
                        "recovered_submission": True,
                    }
                )
                return payload
    recovered = _atomically_select_best_observed_candidate(
        SDKProcessingPayload(summary=artifacts.final_text[:2000]),
        session,
        artifacts,
        recovery_trigger=recovery_trigger,
    )
    # A verified recovery candidate is a publication action, so it
    # intentionally has an empty ``final_script``.  Treat either completion
    # form as recoverable; otherwise provider interruption recovery would
    # discard the already executed candidate and lose the no-reexecution
    # guarantee.
    return recovered if (
        recovered.final_script.strip()
        or recovered.selected_candidate_id.strip()
    ) else None


def _scope_review_surfaced_after_declaration_repair(
    previous: dict[str, Any],
    current: dict[str, Any],
    origin_blockers: list[str],
) -> bool:
    """Compatibility shim: advisory scope differences never force a turn."""

    _ = previous, current, origin_blockers
    return False


def _objective_candidate_repair_prompt(
    validation: dict[str, Any],
    session: CandidateProbeSession,
    *,
    candidate_id: str | None = None,
) -> str:
    """Return only the factual delta needed to repair a failed candidate."""

    wanted_candidate_id = str(
        candidate_id
        or validation.get("selected_candidate_id")
        or validation.get("matched_candidate_id")
        or ""
    ).strip()
    latest = next(
        (
            item
            for item in reversed(session.executions)
            if str(item.get("candidate_id") or "") == wanted_candidate_id
        ),
        session.executions[-1] if session.executions else {},
    )
    execution = latest.get("execution") or {}
    probe_dir = str(latest.get("probe_dir") or "")
    stderr = str(execution.get("stderr_tail") or "")
    if probe_dir:
        stderr = stderr.replace(probe_dir, "<candidate_workspace>").replace(
            probe_dir.replace("\\", "/"),
            "<candidate_workspace>",
        )
    stderr = re.sub(
        r"(?i)(?<![A-Za-z0-9_])[A-Z]:[\\/][^\r\n]*",
        "<private_path>",
        stderr,
    )[-1000:]
    artifacts = []
    for artifact in latest.get("artifacts") or []:
        if not isinstance(artifact, dict):
            continue
        diff = artifact.get("workbook_diff") or {}
        artifacts.append(
            {
                "name": artifact.get("name"),
                "readable": artifact.get("readable"),
                "changed_cell_count": diff.get("changed_cell_count"),
                "new_formula_error_cells": list(
                    artifact.get("new_formula_error_cells") or []
                )[:12],
                "proven_formula_issues": list(
                    diff.get("proven_formula_issues") or []
                )[:8],
            }
        )
    delta = {
        "candidate_id": latest.get("candidate_id"),
        "reason": validation.get("reason"),
        "factual_blockers": list(validation.get("factual_blockers") or [])[:12],
        "submission_failure": (
            dict(validation.get("submission_failure"))
            if isinstance(validation.get("submission_failure"), dict)
            else None
        ),
        "execution": {
            "ok": execution.get("ok"),
            "returncode": execution.get("returncode"),
            "stderr_tail": stderr,
        },
        "artifacts": artifacts,
    }
    submission_failure = delta.get("submission_failure")
    if isinstance(submission_failure, dict):
        action_instruction = (
            "The selected candidate was not published. Do not treat this as an empty script or rerun it. "
            "Either select another observed candidate that is explicitly publishable, or call "
            "execute_candidate with one complete revised argparse script from the original input. "
        )
    else:
        action_instruction = (
            "Call execute_candidate with one complete revised argparse script that reads the original input workspace. "
        )
    return (
        "Continue the same Processing task. The last candidate has an objective execution or artifact "
        "failure; advisory scope or formula-pattern hints are intentionally omitted because they cannot "
        "prove the business answer wrong. Repair the factual delta below without manufacturing inputs or "
        "overwriting operands merely to silence an error. "
        + action_instruction
        + "Then finish by selecting the intended observed candidate_id with an empty final_script when a "
        "publishable candidate exists.\n"
        + json.dumps(delta, ensure_ascii=False, separators=(",", ":"), default=str)
    )


def _materialize_selected_candidate(
    payload: SDKProcessingPayload,
    session: CandidateProbeSession | None,
    artifacts: SDKProcessingArtifacts,
) -> SDKProcessingPayload:
    """Validate a model-selected candidate without turning it into a new script.

    Earlier versions copied the private candidate script into
    ``payload.final_script``.  The outer runner interprets that field as a new
    completion and executed the same script again.  A selected candidate is a
    publication action, not a request to regenerate or replay it.
    """

    if payload.completion_status != "completed":
        artifacts.completion_action = SDKCompletionAction(kind=payload.completion_status, selection_origin="model")
        artifacts.candidate_submission = {}
        return payload
    candidate_id = str(payload.selected_candidate_id or "").strip()
    if not candidate_id:
        return payload
    if str(payload.final_script or "").strip():
        failure = {
            "candidate_id": candidate_id,
            "stage": "publication",
            "type": "ambiguous_completion_action",
            "message": "final_script and selected_candidate_id were supplied together; nothing was published",
            "affected_cells": [],
            "submission_status": "not_published",
            "allowed_actions": ["submit_new_complete_script", "select_one_observed_candidate"],
        }
        payload.candidate_probe_validation = {
            "probe_used": bool(session and session.executions),
            "execution_verified": False,
            "reason": "ambiguous_completion_action_contains_script_and_candidate",
            "submission_failure": failure,
        }
        artifacts.completion_action = SDKCompletionAction(
            kind="invalid",
            selection_origin="model",
            candidate_id=candidate_id,
            reason="ambiguous_completion_action_contains_script_and_candidate",
        )
        return payload
    if session is None:
        failure = {
            "candidate_id": candidate_id,
            "stage": "publication",
            "type": "candidate_probe_unavailable",
            "message": "the selected candidate belongs to no active probe session; nothing was published",
            "affected_cells": [],
            "submission_status": "not_published",
            "allowed_actions": ["submit_new_complete_script"],
        }
        payload.candidate_probe_validation = {
            "probe_used": False,
            "execution_verified": False,
            "reason": "selected_candidate_requires_active_probe_session",
            "submission_failure": failure,
        }
        artifacts.completion_action = SDKCompletionAction(
            kind="invalid",
            selection_origin="model",
            candidate_id=candidate_id,
            reason="selected_candidate_requires_active_probe_session",
        )
        return payload
    submission = session.candidate_submission(candidate_id)
    if not submission.get("valid"):
        failure = session.candidate_failure_details(
            candidate_id,
            submission=submission,
        )
        artifacts.transcript.append(
            {
                "role": "runtime",
                "text": "model selected a candidate that failed publication validation",
                "selected_candidate_id": candidate_id,
                "reason": submission.get("reason"),
                "submission_failure": failure,
            }
        )
        payload.candidate_probe_validation = {
            "probe_used": True,
            "execution_verified": False,
            "safe_to_submit": False,
            "reason": submission.get("reason") or "selected_candidate_not_publishable",
            "selected_candidate_id": candidate_id,
            "submission_failure": failure,
        }
        artifacts.completion_action = SDKCompletionAction(
            kind="invalid",
            selection_origin="model",
            candidate_id=candidate_id,
            reason=str(submission.get("reason") or "selected_candidate_not_publishable"),
        )
        return payload
    payload.selected_candidate_id = candidate_id
    session.record_model_selection(candidate_id)
    payload.candidate_probe_validation = session.validation_for_candidate(candidate_id)
    artifacts.candidate_submission = dict(submission)
    artifacts.completion_action = SDKCompletionAction(
        kind="publish_candidate",
        selection_origin="model",
        candidate_id=candidate_id,
        script_path=str(submission.get("script_path") or ""),
        artifact_refs=tuple(
            str(item.get("name") or "")
            for item in submission.get("artifact_refs") or []
            if isinstance(item, dict) and item.get("name")
        ),
        execution_evidence_ref=str(submission.get("execution_evidence_ref") or candidate_id),
    )
    artifacts.transcript.append(
        {
            "role": "runtime",
            "text": "validated model-selected immutable candidate for publication",
            "selected_candidate_id": candidate_id,
            "publication": "candidate_reuse_without_reexecution",
        }
    )
    return payload


def _materialize_persisted_submission_event(
    event: dict[str, Any],
    artifacts: SDKProcessingArtifacts,
) -> SDKProcessingPayload | None:
    """Rehydrate a previously validated submission without a provider turn."""

    candidate_id = str(event.get("candidate_id") or "").strip()
    submission = event.get("submission")
    if not candidate_id or not isinstance(submission, dict) or not submission.get("valid"):
        return None
    payload = SDKProcessingPayload(
        summary="resumed previously validated model submission",
        selected_candidate_id=candidate_id,
        final_script="",
    )
    payload.candidate_probe_validation = {
        "probe_used": True,
        "execution_verified": True,
        "safe_to_submit": True,
        "selected_candidate_id": candidate_id,
        "reason": "resumed_persisted_submission_event",
    }
    artifacts.candidate_submission = dict(submission)
    artifacts.completion_action = SDKCompletionAction(
        kind="publish_candidate",
        selection_origin="model",
        candidate_id=candidate_id,
        script_path=str(submission.get("script_path") or ""),
        artifact_refs=tuple(
            str(item.get("name") or "")
            for item in submission.get("artifact_refs") or []
            if isinstance(item, dict) and item.get("name")
        ),
        execution_evidence_ref=str(
            submission.get("execution_evidence_ref") or candidate_id
        ),
    )
    artifacts.runtime_submission_event = dict(event)
    return payload


async def _confirm_probed_final_script(
    *,
    client: ClaudeSDKClient,
    payload: SDKProcessingPayload,
    artifacts: SDKProcessingArtifacts,
    session: CandidateProbeSession | None,
    prompt_payload: dict[str, Any],
    graph_session: OperationGraphSession,
) -> SDKProcessingPayload:
    """Resolve completion intent and repair only objective candidate failures.

    A direct ``final_script`` is deliberately left for the outer runner to
    execute once.  Only an explicitly selected, already executed candidate is
    handed to the publication path.
    """

    requested_candidate = bool(str(payload.selected_candidate_id or "").strip())
    explicit_invalid_candidate = False
    payload = _materialize_selected_candidate(payload, session, artifacts)
    if payload.completion_status != "completed":
        # Asking the caller is a terminal non-delivery action, not a failed
        # candidate and not permission to recover a previous candidate.
        return payload
    if artifacts.completion_action is not None and artifacts.completion_action.kind == "invalid":
        failure = (payload.candidate_probe_validation or {}).get("submission_failure")
        failure_stage = str((failure or {}).get("stage") or "")
        failure_candidate_id = str(
            (failure or {}).get("candidate_id")
            or payload.selected_candidate_id
            or ""
        ).strip()
        # A real candidate-local execution/artifact/recalculation failure is
        # eligible for the existing same-session objective repair. Protocol,
        # identity, unknown-candidate, and ambiguous completion failures are
        # not semantic repair prompts and remain strict rejections.
        if (
            session is not None
            and failure_candidate_id
            and (
                failure_stage in {"execution", "artifact", "recalculation"}
                or (
                    (failure or {}).get("type") == "static_formula_cycle"
                    and (failure or {}).get("evidence_source") == "static_formula_topology"
                )
            )
            and session.remaining_executions > 0
        ):
            payload.selected_candidate_id = failure_candidate_id
            session.configure_task_contract(payload.task_contract)
            validation = session.validation_for_candidate(failure_candidate_id)
            payload.candidate_probe_validation = validation
            explicit_invalid_candidate = True
        else:
            return payload
    if requested_candidate and not payload.final_script.strip() and not explicit_invalid_candidate:
        return payload
    if session is None:
        if payload.final_script.strip():
            artifacts.completion_action = SDKCompletionAction(
                kind="execute_script",
                selection_origin="model",
            )
        _attach_candidate_probe_validation(payload, session)
        return payload

    session.configure_task_contract(payload.task_contract)
    validation = _attach_candidate_probe_validation(payload, session)

    # A direct script has not yet run in this session.  It remains an explicit
    # completion and must be executed by the outer runtime exactly once.
    if payload.final_script.strip() and not validation.get("matched_candidate_id"):
        artifacts.completion_action = SDKCompletionAction(
            kind="execute_script",
            selection_origin="model",
        )
        return payload

    if validation.get("execution_verified") or validation.get("infrastructure_unknown"):
        return payload
    if not validation.get("factual_blockers"):
        return payload
    if session.remaining_executions <= 0:
        if explicit_invalid_candidate:
            return payload
        return _atomically_select_best_observed_candidate(
            payload,
            session,
            artifacts,
            recovery_trigger="explicit_completion_failed_and_probe_budget_exhausted",
        )

    artifacts.transcript.append(
        {
            "role": "runtime",
            "text": "requesting one same-session repair for an objective execution or artifact failure",
            "candidate_probe_validation": validation,
        }
    )
    try:
        confirmation_text, confirmation_result = await _query_and_drain_with_provider_retry(
            client,
            _objective_candidate_repair_prompt(
                validation,
                session,
                candidate_id=(
                    str(validation.get("selected_candidate_id") or "").strip()
                    or str(validation.get("matched_candidate_id") or "").strip()
                    or None
                ),
            ),
            artifacts,
        )
    except ProcessingRuntimeSubmission as stop:
        # A validated tool submission is a terminal SUCCESS, not a provider
        # failure.  `_drain` raises this to stop provider generation, and the
        # initial orchestrator turn already handles it -- but this confirmation
        # turn did not, so the exception escaped run_processing_orchestrator and
        # the whole task failed with no artifact at all.  Observed on 4 of 8
        # zero-artifact slots; see audit_a_rescore/RERUN_REQUIRED.md.
        submission_payload = _materialize_persisted_submission_event(
            stop.submission_event,
            artifacts,
        )
        if submission_payload is None:
            # Cannot rehydrate -> preserve the previous behaviour exactly.
            raise
        artifacts.final_text = ""
        return submission_payload
    except Exception as exc:
        if not _is_transient_provider_exception(exc):
            raise
        if explicit_invalid_candidate:
            return payload
        return _atomically_select_best_observed_candidate(
            payload,
            session,
            artifacts,
            recovery_trigger="provider_interruption_during_objective_repair",
        )
    _merge_result_usage(artifacts, confirmation_result)
    artifacts.final_text = confirmation_text
    _stop_incomplete_result(confirmation_result, artifacts, session)
    if _is_transient_provider_text(confirmation_text):
        if explicit_invalid_candidate:
            return payload
        return _atomically_select_best_observed_candidate(
            payload,
            session,
            artifacts,
            recovery_trigger="provider_error_text_during_objective_repair",
        )
    _raise_if_transient_provider_text(confirmation_text)
    confirmed, parse_report = _try_parse_payload_with_report(confirmation_text)
    parse_report["stage"] = "same_session_candidate_objective_repair"
    artifacts.payload_parse_reports.append(parse_report)
    artifacts.transcript.append(
        {
            "role": "runtime",
            "text": "payload parse completed for objective candidate repair",
            "payload_parse_report": parse_report,
        }
    )
    if confirmed is None:
        if explicit_invalid_candidate:
            return payload
        return _atomically_select_best_observed_candidate(
            payload,
            session,
            artifacts,
            recovery_trigger="objective_repair_response_unparseable",
        )

    artifacts.final_text = confirmation_text
    confirmed = _attach_validated_operation_graph(
        confirmed,
        prompt_payload=prompt_payload,
        parse_report=parse_report,
        graph_session=graph_session,
    )
    requested_candidate = bool(str(confirmed.selected_candidate_id or "").strip())
    # A new model completion supersedes the failed action, not its audit trail.
    artifacts.completion_action = None
    artifacts.candidate_submission = {}
    confirmed = _materialize_selected_candidate(confirmed, session, artifacts)
    if requested_candidate and not confirmed.final_script.strip():
        return confirmed
    session.configure_task_contract(confirmed.task_contract)
    confirmed_validation = _attach_candidate_probe_validation(confirmed, session)
    if confirmed.final_script.strip() and not confirmed_validation.get("matched_candidate_id"):
        artifacts.completion_action = SDKCompletionAction(
            kind="execute_script",
            selection_origin="model",
        )
        return confirmed
    if confirmed_validation.get("execution_verified") or confirmed_validation.get(
        "infrastructure_unknown"
    ):
        return confirmed
    if explicit_invalid_candidate:
        # The model explicitly selected this candidate.  A repair response that
        # still has factual blockers must not silently replace it with a
        # runtime-ranked candidate; the next model turn owns the decision.
        return confirmed
    return _atomically_select_best_observed_candidate(
        confirmed,
        session,
        artifacts,
        recovery_trigger="objective_repair_completion_failed",
    )

_EXPLICIT_PREPASS_SYSTEMS = {
    "tabular_optimizer": TABULAR_OPTIMIZER_SYSTEM,
    "csv_rule_binder": CSV_RULE_BINDER_SYSTEM,
    "csv_schema_projector": CSV_SCHEMA_PROJECTOR_SYSTEM,
    "csv_numeric_order_reviewer": CSV_NUMERIC_ORDER_REVIEWER_SYSTEM,
    "workbook_editor": WORKBOOK_EDITOR_SYSTEM,
}


def _required_explicit_prepass_agents(prompt_payload: dict[str, Any]) -> list[str]:
    # Forced specialist passes used to be selected by deterministic IR and
    # replay classifiers.  That made a weaker parser control both cost and task
    # decomposition.  The primary model may still delegate explicitly through
    # its normal tools, but no parser-selected prepass runs in production.
    _ = prompt_payload
    return []


async def _run_explicit_subagent_prepasses(
    *,
    workspace_root: str | Path,
    cfg: SDKProcessingConfig,
    env: dict[str, str],
    settings: str | None,
    setting_sources: list[str] | None,
    prompt_payload: dict[str, Any],
    artifacts: SDKProcessingArtifacts,
) -> list[dict[str, Any]]:
    if not cfg.explicit_subagent_prepass or cfg.short_context_mode:
        return []
    required = os.getenv("DF_PROCESSING_SDK_PREPASS_REQUIRED", "0").strip().lower() in {"1", "true", "yes", "on"}
    prepass_names = _required_explicit_prepass_agents(prompt_payload)
    if not prepass_names:
        return []

    # Phase 8: run independent specialist prepasses concurrently instead of
    # serially. Each prepass is an isolated ClaudeSDKClient query that only
    # reads the same public task payload and returns its own specialist JSON;
    # they have no ordering dependency. Serial execution of 4 prepasses was the
    # dominant cause of the 420s task-timeouts (80% of RIT30 failures). Running
    # them with asyncio.gather collapses wall-clock time from sum() to max().
    sub_prompt = (
        "Run your specialist pass on this public DataFlow-Table task. "
        "Return only your specialist JSON report; do not write final code.\n\n"
        + json.dumps(_prompt_safe_payload(prompt_payload), ensure_ascii=False, indent=2, default=str)
    )

    async def _run_single_prepass(name: str) -> dict[str, Any]:
        system_prompt = _EXPLICIT_PREPASS_SYSTEMS[name]
        model_name = cfg.model_for_node(name)
        options = _build_prepass_options(
            workspace_root=workspace_root,
            cfg=cfg,
            env=env,
            system_prompt=system_prompt,
            model_name=model_name,
            settings=settings,
            setting_sources=setting_sources,
        )
        sub_artifacts = SDKProcessingArtifacts()
        try:
            if is_openai_compatible_model(model_name):
                routed = await asyncio.to_thread(
                    call_openai_compatible_text,
                    base_url=provider_base_url_from_env(env),
                    api_key=provider_key_from_env(env),
                    model=model_name,
                    system_prompt=system_prompt,
                    user_prompt=sub_prompt,
                    timeout_sec=max(1.0, float(os.getenv("DF_PROCESSING_SDK_PROVIDER_TIMEOUT_SEC", "300"))),
                    max_tokens=max(1024, int(os.getenv("DF_PROCESSING_SDK_FAST_PREPASS_MAX_TOKENS", "4096"))),
                    retries=max(0, int(os.getenv("DF_PROCESSING_SDK_PROVIDER_RETRIES", "2"))),
                    retry_delay_sec=max(0.0, float(os.getenv("DF_PROCESSING_SDK_PROVIDER_RETRY_DELAY_SEC", "1.5"))),
                )
                text = routed.text
                sub_artifacts.final_text = text
                sub_artifacts.duration_ms = routed.duration_ms
                sub_artifacts.usage.update(routed.usage)
                sub_artifacts.transcript.append(
                    {
                        "role": "assistant",
                        "text": text,
                        "provider_stage": "explicit_subagent_prepass",
                        "subagent": name,
                        "model": routed.model,
                        "transport": routed.transport,
                        "reasoning_chars": routed.reasoning_chars,
                    }
                )
                result = None
            else:
                async with ClaudeSDKClient(options=options) as client:
                    text, result = await _query_and_drain_with_provider_retry(client, sub_prompt, sub_artifacts)
                    sub_artifacts.final_text = text
                    _merge_result_usage(sub_artifacts, result)
        except ProcessingRuntimePause:
            raise
        except Exception as exc:
            text = ""
            sub_artifacts.parse_error = repr(exc)
            sub_artifacts.transcript.append(
                {
                    "role": "runtime",
                    "text": f"explicit subagent prepass {name} failed with provider/runtime error: {type(exc).__name__}: {exc}",
                    "provider_stage": "explicit_subagent_prepass",
                    "subagent": name,
                    "model": model_name,
                    "transport": "openai_compatible_chat_completions"
                    if is_openai_compatible_model(model_name)
                    else "claude_agent_sdk",
                    "degraded": not required,
                }
            )
            if required:
                return {"__name__": name, "__artifacts__": sub_artifacts, "__raise__": exc}
        return {
            "__name__": name,
            "__artifacts__": sub_artifacts,
            "__raise__": None,
            "agent": name,
            "text": text,
            "model": model_name,
            "transport": "openai_compatible_chat_completions"
            if is_openai_compatible_model(model_name)
            else "claude_agent_sdk",
            "status": "ok" if text else "provider_error_degraded",
            "tool_call_count": len(sub_artifacts.tool_calls),
            "num_turns": sub_artifacts.num_turns,
            "usage": sub_artifacts.usage,
            "cost": sub_artifacts.total_cost_usd,
        }

    results = await asyncio.gather(*[_run_single_prepass(name) for name in prepass_names])

    reports: list[dict[str, Any]] = []
    for item in results:
        sub_artifacts = item.pop("__artifacts__")
        name = item.pop("__name__")
        raise_exc = item.pop("__raise__")
        # Merge artifacts in deterministic name order to keep transcripts stable.
        artifacts.merge(sub_artifacts)
        if raise_exc is not None:
            raise raise_exc
        reports.append(item)
    return reports


class ProcessingRuntimePause(RuntimeError):
    """Stop provider generation after a persisted non-model runtime decision."""

    def __init__(self, control_event: dict[str, Any]):
        self.control_event = dict(control_event)
        super().__init__(str(control_event.get("decision") or "pause_diagnosis"))


class ProcessingRuntimeSubmission(RuntimeError):
    """Stop provider generation after a validated model tool submission."""

    def __init__(self, submission_event: dict[str, Any]):
        self.submission_event = dict(submission_event)
        super().__init__("model_submission_committed")


def _pause_sdk_context(code: str, message: str, artifacts=None, *, session_id=None) -> None:
    """A CLI state/compaction failure is not a malformed model answer."""
    from ..runtime.execution_events import make_execution_event
    event = make_execution_event(
        stage="model_session", code=code, state="interrupted",
        origin="external_infrastructure" if code == "context_state_write_failed" else "harness",
        model_actionable=False, termination_kind="interruption",
        recovery_action="wait_operator", safe_to_retry=False,
        cause_evidence={"message": str(message or "no diagnostic text returned")[:4000], "session_id": session_id},
    )
    control = {"decision": "pause_diagnosis", "execution_event": event}
    if artifacts is not None:
        _record_candidate_probe_usage(artifacts, getattr(artifacts, "_candidate_probe_session", None))
        control.update(sdk_usage=dict(artifacts.usage), transcript=list(artifacts.transcript),
                       candidate_probe_report=dict(artifacts.candidate_probe_report or {}))
    raise ProcessingRuntimePause(control)


def _prepare_sdk_state_env(workspace_root, env):
    """Stable per-workspace CLI state; no global environment or credential changes."""
    configured = env.get("CLAUDE_CONFIG_DIR") or os.environ.get("CLAUDE_CONFIG_DIR")
    workspace = Path(workspace_root).resolve()
    state = Path(configured).resolve() if configured else (
        workspace.parent / ".sdk-state" / hashlib.sha256(str(workspace).encode()).hexdigest()[:16]
    )
    child_env = {**os.environ, **env, "CLAUDE_CONFIG_DIR": str(state)}
    # Exercise directory creation and atomic replacement in an actual child.
    # This is local only, with the same inherited OS/sandbox permissions.
    probe = (
        "import pathlib,tempfile,os; "
        "p=pathlib.Path(os.environ['CLAUDE_CONFIG_DIR'])/'projects'; "
        "p.mkdir(parents=True,exist_ok=True); "
        "d=tempfile.TemporaryDirectory(prefix='state-probe-',dir=p); "
        "a=pathlib.Path(d.name)/'a'; b=a.with_name('b'); "
        "a.write_text('ok'); a.replace(b); assert b.read_text()=='ok'; b.unlink(); d.cleanup()"
    )
    try:
        # Parent -X utf8 is not inherited by children. Capture bytes rather
        # than letting a reader thread lose localized Windows error text.
        check = subprocess.run([sys.executable, "-X", "utf8", "-B", "-c", probe], env=child_env,
                               capture_output=True, timeout=20,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if check.returncode:
            diagnostic = (check.stderr or b"")
            if isinstance(diagnostic, bytes):
                diagnostic = diagnostic.decode("utf-8", errors="replace")
            _pause_sdk_context("context_state_write_failed",
                               diagnostic or f"state preflight exited {check.returncode} without stderr")
    except (OSError, subprocess.TimeoutExpired) as exc:
        _pause_sdk_context("context_state_write_failed", f"state preflight: {type(exc).__name__}: {exc}")
    return {**env, "CLAUDE_CONFIG_DIR": str(state)}


def _context_failure_code(text: str) -> str | None:
    # Exact SDK terminal prefix only, never search tool output or generated code.
    if not re.match(r"^Prompt is too long\s*[·:.\-]\s*automatic compaction failed:", (text or "").strip(), re.I):
        return None
    if re.search(r"\b(?:EPERM|EACCES)\b.*\b(?:mkdir|open|write|rename)\b", text, re.I | re.S):
        return "context_state_write_failed"
    return "context_compaction_failed"


async def _drain(client: ClaudeSDKClient, artifacts: SDKProcessingArtifacts) -> tuple[str, ResultMessage | None]:
    last_text = ""
    result: ResultMessage | None = None
    # One SDK query can contain many model/tool turns. Bound silence between
    # messages, not the lifetime of a healthy, progressing agent session.
    idle_timeout = _response_idle_timeout_seconds()
    messages = client.receive_response().__aiter__()
    while True:
        try:
            message = await _next_response_message(
                messages, idle_timeout, getattr(artifacts, "_tool_activity_tracker",
                    getattr(artifacts, "_candidate_probe_session", None)))
        except StopAsyncIteration:
            break
        if isinstance(message, AssistantMessage):
            text = _collect_text(message)
            if text:
                last_text = text
                artifacts.transcript.append({"role": "assistant", "text": text})
            for block in message.content:
                if isinstance(block, ToolUseBlock):
                    artifacts.tool_calls.append(
                        {
                            "name": block.name,
                            "id": block.id,
                            "input": getattr(block, "input", None),
                        }
                    )
        elif isinstance(message, ResultMessage):
            result = message
        session = getattr(artifacts, "_candidate_probe_session", None)
        submission_event = (
            session.pending_submission()
            if session is not None and hasattr(session, "pending_submission")
            else None
        )
        if isinstance(submission_event, dict) and submission_event:
            artifacts.runtime_submission_event = dict(submission_event)
            artifacts.transcript.append(
                {
                    "role": "runtime",
                    "text": "validated model submission received; stopping provider generation",
                    "submission_event": dict(submission_event),
                }
            )
            raise ProcessingRuntimeSubmission(submission_event)
        terminal_text = last_text
        if isinstance(message, ResultMessage):
            for detail in [getattr(message, "result", None), *(getattr(message, "errors", None) or [])]:
                if isinstance(detail, str) and _context_failure_code(detail):
                    terminal_text = detail
                    break
        failure = _context_failure_code(terminal_text)
        if failure:
            if isinstance(message, ResultMessage):
                _merge_result_usage(artifacts, message)
            _pause_sdk_context(failure, terminal_text, artifacts,
                               session_id=getattr(message, "session_id", None))
        control_event = getattr(session, "pending_control_event", None)
        if isinstance(control_event, dict) and control_event:
            artifacts.runtime_control_event = dict(control_event)
            artifacts.transcript.append(
                {
                    "role": "runtime",
                    "text": "processing runtime paused before the next provider action",
                    "runtime_control_event": dict(control_event),
                }
            )
            raise ProcessingRuntimePause(control_event)
    return last_text, result


def _response_idle_timeout_seconds() -> float:
    """Network silence only; local activity and the task owner have clocks."""
    return max(0.0, float(os.getenv("DF_PROCESSING_SDK_RESPONSE_IDLE_TIMEOUT_SEC",
                                   os.getenv("DF_PROCESSING_SDK_PROVIDER_TIMEOUT_SEC", "300"))))


async def _next_response_message(messages, idle_timeout, session):
    if not idle_timeout:
        return await messages.__anext__()
    pending = asyncio.ensure_future(messages.__anext__())
    idle_since = time.monotonic()
    try:
        while True:
            done, _ = await asyncio.wait({pending}, timeout=min(0.25, idle_timeout))
            if done:
                return pending.result()
            if int(getattr(session, "active_tool_calls", 0)) > 0:
                # Do not cancel an executing tool as a network failure. Local
                # execution limits and the enclosing task deadline still apply.
                idle_since = time.monotonic()
            elif time.monotonic() - idle_since >= idle_timeout:
                raise asyncio.TimeoutError("provider response idle without local tool activity")
    finally:
        if not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


async def _query_and_drain_with_provider_retry(
    client: ClaudeSDKClient,
    prompt: str,
    artifacts: SDKProcessingArtifacts,
) -> tuple[str, ResultMessage | None]:
    _install_sdk_parser_compat_shim()
    retries = max(0, int(os.getenv("DF_PROCESSING_SDK_PROVIDER_RETRIES", "2")))
    base_delay = max(0.0, float(os.getenv("DF_PROCESSING_SDK_PROVIDER_RETRY_DELAY_SEC", "8")))
    last_text = ""
    last_result: ResultMessage | None = None
    last_error: BaseException | None = None
    for attempt_index in range(retries + 1):
        timeout_sec = max(0.0, float(os.getenv("DF_PROCESSING_SDK_PROVIDER_TIMEOUT_SEC", "300")))
        progress_before = (len(artifacts.transcript), len(artifacts.tool_calls))
        try:
            last_text, last_result = await _query_and_drain_once(client, prompt, artifacts)
        except ProcessingRuntimeSubmission:
            # A validated tool submission is a normal terminal action, not a
            # provider failure and must never be retried or format-repaired.
            raise
        except asyncio.TimeoutError as exc:
            last_error = RuntimeError(f"provider query timed out after {timeout_sec:g} seconds without SDK progress; session not replayed")
            artifacts.transcript.append(
                {
                    "role": "runtime",
                    "text": str(last_error),
                    "provider_attempt": attempt_index + 1,
                    "provider_retries": retries,
                    "retryable": False,
                    "runtime_budget": _provider_runtime_budget_snapshot(
                        prompt=prompt,
                        timeout_sec=timeout_sec,
                        retries=retries,
                        retry_delay_sec=base_delay,
                    ),
                }
            )
            # A cancelled receiver does not prove the remote query or its
            # tools stopped. Resending the task could duplicate paid work.
            raise last_error from exc
        except Exception as exc:
            last_error = exc
            progressed = progress_before != (len(artifacts.transcript), len(artifacts.tool_calls))
            retryable = _is_transient_provider_exception(exc) and attempt_index < retries and not progressed
            artifacts.transcript.append(
                {
                    "role": "runtime",
                    "text": f"provider query failed: {type(exc).__name__}: {exc}",
                    "provider_attempt": attempt_index + 1,
                    "provider_retries": retries,
                    "retryable": retryable,
                    "runtime_budget": _provider_runtime_budget_snapshot(
                        prompt=prompt,
                        timeout_sec=timeout_sec,
                        retries=retries,
                        retry_delay_sec=base_delay,
                    ),
                }
            )
            if not retryable:
                raise
            if base_delay:
                await asyncio.sleep(base_delay * (attempt_index + 1))
            continue
        _stop_provider_admission_response(last_text, last_result, artifacts)
        if (not _is_transient_provider_text(last_text) or attempt_index >= retries
                or len(artifacts.tool_calls) != progress_before[1]):
            return last_text, last_result
        artifacts.transcript.append(
            {
                "role": "runtime",
                "text": f"transient provider response; retrying query {attempt_index + 1}/{retries}",
                "provider_attempt": attempt_index + 1,
                "provider_retries": retries,
                "retryable": True,
                "runtime_budget": _provider_runtime_budget_snapshot(
                    prompt=prompt,
                    timeout_sec=timeout_sec,
                    retries=retries,
                    retry_delay_sec=base_delay,
                ),
            }
        )
        if base_delay:
            await asyncio.sleep(base_delay * (attempt_index + 1))
    if last_error is not None:
        raise RuntimeError(f"provider query failed after retries: {last_error}") from last_error
    return last_text, last_result


def _record_model_visible(**kwargs: Any) -> None:
    """Best-effort model-visible snapshot; auditing must never break a run.

    Imported lazily because ``..runtime`` pulls in the package ``__init__``,
    which imports this module back.
    """

    try:
        from ..runtime.model_visible_snapshot import record_model_visible

        record_model_visible(**kwargs)
    except Exception:
        return


async def _query_and_drain_once(
    client: ClaudeSDKClient,
    prompt: str,
    artifacts: SDKProcessingArtifacts,
) -> tuple[str, ResultMessage | None]:
    _record_model_visible(user_message=prompt, phase="provider_query")
    timeout_sec = max(0.0, float(os.getenv("DF_PROCESSING_SDK_PROVIDER_TIMEOUT_SEC", "300")))
    if timeout_sec:
        await asyncio.wait_for(client.query(prompt), timeout_sec)
    else:
        await client.query(prompt)
    return await _drain(client, artifacts)


def _provider_runtime_budget_snapshot(
    *,
    prompt: str,
    timeout_sec: float,
    retries: int,
    retry_delay_sec: float,
) -> dict[str, Any]:
    """Capture non-secret runtime-budget knobs when SDK provider calls stall."""

    tracked_env = {
        "DF_PROCESSING_SDK_MODEL": os.getenv("DF_PROCESSING_SDK_MODEL", ""),
        "DF_PROCESSING_SDK_MAX_TURNS": os.getenv("DF_PROCESSING_SDK_MAX_TURNS", ""),
        "DF_PROCESSING_SDK_SUBAGENT_MAX_TURNS": os.getenv("DF_PROCESSING_SDK_SUBAGENT_MAX_TURNS", ""),
        "DF_PROCESSING_SDK_EXPLICIT_SUBAGENT_PREPASS": os.getenv("DF_PROCESSING_SDK_EXPLICIT_SUBAGENT_PREPASS", ""),
        "DF_PROCESSING_SDK_SEMANTIC_GATE": os.getenv("DF_PROCESSING_SDK_SEMANTIC_GATE", ""),
        "DF_PROCESSING_SDK_THINKING": os.getenv("DF_PROCESSING_SDK_THINKING", ""),
        "DF_PROCESSING_SDK_MAX_THINKING_TOKENS": os.getenv("DF_PROCESSING_SDK_MAX_THINKING_TOKENS", ""),
        "DF_PROCESSING_SDK_EFFORT": os.getenv("DF_PROCESSING_SDK_EFFORT", ""),
        "DF_PROCESSING_SDK_HYGIENE_MEMORY_PROFILE": os.getenv("DF_PROCESSING_SDK_HYGIENE_MEMORY_PROFILE", ""),
        "DF_PROCESSING_SDK_INITIAL_SKILL_MATCHES": os.getenv("DF_PROCESSING_SDK_INITIAL_SKILL_MATCHES", ""),
        "DF_PROCESSING_SDK_INITIAL_LESSON_MATCHES": os.getenv("DF_PROCESSING_SDK_INITIAL_LESSON_MATCHES", ""),
        "DF_PROCESSING_SDK_REPLAY_LESSON_BUDGET": os.getenv("DF_PROCESSING_SDK_REPLAY_LESSON_BUDGET", ""),
        "DF_PROCESSING_SDK_DISABLE_EXPERIENCE_REPLAY": os.getenv("DF_PROCESSING_SDK_DISABLE_EXPERIENCE_REPLAY", ""),
        "DF_PROCESSING_SDK_ULTRA_COMPACT_PROMPT": os.getenv("DF_PROCESSING_SDK_ULTRA_COMPACT_PROMPT", ""),
    }
    return {
        "schema_version": "dataflow.sdk_provider_runtime_budget.v1",
        "provider_timeout_sec": timeout_sec,
        "provider_retries": retries,
        "provider_retry_delay_sec": retry_delay_sec,
        "prompt_chars": len(prompt),
        "prompt_lines": prompt.count("\n") + 1,
        "tracked_env": {key: value for key, value in tracked_env.items() if value},
        "diagnostic_policy": [
            "provider/runtime timeouts are infrastructure events, not semantic lessons",
            "use this snapshot to lower prompt pressure, thinking, prepass, or raise timeout before changing lessons",
        ],
    }


def _chat_stop(artifacts, session, code, *, origin="provider", limited=False, evidence=None):
    """Persist truthful responsibility without asking the model to fix the host."""
    from ..runtime.execution_events import make_execution_event

    _record_candidate_probe_usage(artifacts, session)
    control = {
        "decision": "stop_resource_limit" if limited else "pause_diagnosis",
        "execution_event": make_execution_event(
            stage="provider_request" if origin == "provider" else "model_session",
            code=code, state="interrupted", origin="none" if limited else origin,
            model_actionable=False,
            termination_kind="resource_limit" if limited else "interruption",
            recovery_action="none" if limited else "wait_operator", safe_to_retry=False,
            cause_evidence=dict(evidence or {}),
        ),
        "sdk_usage": dict(artifacts.usage), "transcript": list(artifacts.transcript),
        "candidate_probe_report": dict(artifacts.candidate_probe_report),
    }
    artifacts.runtime_control_event = control
    raise ProcessingRuntimePause(control)


def _chat_tool_text(response: dict[str, Any]) -> str:
    """Return actual tool text, not a second JSON/MCP wrapper around it."""
    blocks = response.get("content") or []
    if any(not isinstance(block, dict) or block.get("type") != "text" for block in blocks):
        raise ValueError("Chat processing tools must return text content")
    text = "\n".join(str(block.get("text") or "") for block in blocks)
    structured = response.get("structuredContent")
    # _err supplies both a text-only MCP fallback and complete structured facts.
    # Direct chat need not carry the fallback twice. Match its exact renderer;
    # unknown text, extra blocks and differing diagnostics must remain intact.
    if (response.get("isError") is True and len(blocks) == 1
            and isinstance(structured, dict)
            and structured.get("schema_version") == "tableflow.processing.error.v1"):
        error = structured.get("error")
        if (isinstance(error, dict) and isinstance(error.get("code"), str)
                and isinstance(error.get("message"), str)
                and isinstance(error.get("details"), dict)):
            expected = f"ERROR [{error['code']}]: {error['message']}"
            if error["details"]:
                expected += " details=" + json.dumps(
                    error["details"], ensure_ascii=False, allow_nan=False,
                    separators=(",", ":"), default=str,
                )[:2400]
            if text == expected:
                text = json.dumps(structured, ensure_ascii=False, allow_nan=False,
                                  separators=(",", ":"))
    if structured is not None:
        try:
            represented = _json_equal(json.loads(text), structured)
        except (ValueError, TypeError):
            represented = False
        if not represented:
            text += "\n" + json.dumps({"structuredContent": structured}, ensure_ascii=False, allow_nan=False)
    if response.get("isError"):
        text = "ERROR: " + text
    return text or "Tool returned no content."


def _chat_json_arguments(raw: str) -> dict[str, Any]:
    def pairs(values):
        result = {}
        for key, value in values:
            if key in result:
                raise ValueError("Duplicate argument key")
            result[key] = value
        return result

    def bad_constant(value):
        raise ValueError("Non-finite JSON argument")

    result = json.loads(raw, object_pairs_hook=pairs, parse_constant=bad_constant)
    if not isinstance(result, dict):
        raise ValueError("Tool arguments must be one JSON object")
    return result


def _chat_completion_contract(wire_tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Extend the existing terminal action, not the execution backend.

    A normal submission still delegates to the unchanged candidate owner.
    Legitimate non-delivery outcomes use the same payload validation as the
    existing runner, without restoring a second final-JSON protocol.
    """
    result = copy.deepcopy(wire_tools)
    for item in result:
        function = item["function"]
        if function["name"] != "submit_candidate":
            continue
        function["description"] = (
            "Finish by submitting a saved candidate_id, without running code again; summary is optional. "
            "Alternatively finish without a file: completion_status=needs_clarification "
            "requires summary and questions; unsupported requires summary and limitations. "
            "Never combine a candidate with a non-delivery status."
        )
        function["parameters"] = {
            "type": "object", "additionalProperties": False,
            "properties": {
                "candidate_id": {"type": "string"},
                "completion_status": {"type": "string", "enum": ["needs_clarification", "unsupported"]},
                "summary": {"type": "string"},
                "questions": {"type": "array", "items": {"type": "string"}},
                "limitations": {"type": "array", "items": {"type": "string"}},
            },
            "anyOf": [{"required": ["candidate_id"]}, {"required": ["completion_status", "summary"]}],
        }
    return result


def _chat_non_delivery_payload(arguments: dict[str, Any]):
    if "completion_status" not in arguments:
        return None, ""
    status = arguments.get("completion_status")
    if not isinstance(status, str) or status not in {"needs_clarification", "unsupported"}:
        return None, "Use needs_clarification or unsupported, or submit only candidate_id."
    allowed = {"completion_status", "summary", "questions", "limitations"}
    if set(arguments) - allowed:
        return None, "Non-delivery must not include a candidate or execution/delivery fields."
    if (not isinstance(arguments.get("summary"), str)
            or any(not isinstance(arguments.get(key, []), list)
                   or any(not isinstance(value, str) for value in arguments.get(key, []))
                   for key in ("questions", "limitations"))):
        return None, "Provide a text summary and a list of text questions or limitations."
    payload = SDKProcessingPayload(**arguments)
    error = _completion_action_error(payload)
    return (None, error) if error else (payload, "")


async def _run_chat_orchestrator(
    *, workspace_root, cfg, env, prompt, artifacts, graph_session,
    candidate_probe_session, activity_tracker, task_deadline_monotonic,
):
    """Provider-neutral interaction loop over the existing execution owner.

    Reads/writes are serial, tool results are preserved, and only a validated
    persisted model submission can end successfully. No format-repair session,
    inferred candidate selection, semantic ranking or provider auto-retry.
    """
    tools = build_processing_mcp_server(
        workspace_root, operation_graph_session=graph_session,
        candidate_probe_session=candidate_probe_session, tool_surface="core",
        activity_tracker=activity_tracker, as_tool_definitions=True,
    )
    allowed = set(cfg.allowed_tools)
    denied = set(cfg.disallowed_tools)
    tools = [tool for tool in tools
             if (tool.name in allowed or "mcp__table_processing__" + tool.name in allowed)
             and tool.name not in denied and "mcp__table_processing__" + tool.name not in denied]
    if not tools:
        raise ValueError("No processing tools authorized for Chat protocol")
    by_name = {tool.name: tool for tool in tools}
    wire_tools = _chat_completion_contract(chat_tool_definitions(tools))
    system = select_orchestrator_system_prompt(CORE_CHAT_ORCHESTRATOR_SYSTEM)
    messages = [{"role": "system", "content": system}, {"role": "user", "content": prompt}]
    _record_model_visible(system_prompt=system, phase="options")
    _record_model_visible(user_message=prompt, phase="provider_query")
    native = cfg.provider_protocol == "anthropic_messages_direct"
    raw_options = env.get("DF_PROCESSING_SDK_MESSAGES_OPTIONS") or os.getenv("DF_PROCESSING_SDK_MESSAGES_OPTIONS")
    native_options = messages_options(_chat_json_arguments(raw_options) if raw_options else None) if native else None
    contract = {
        "provider_protocol": cfg.provider_protocol, "model": cfg.model_name,
        "tool_names": list(by_name), "temperature": cfg.chat_temperature,
        "max_tokens": cfg.chat_max_output_tokens, "stream": False,
        "parallel_tool_calls": False, "reasoning_effort": cfg.chat_reasoning_effort,
        "native_thinking_mapping": "not_applied", "dollar_cost_source": "caller_provider_accounting",
        "tool_result_presentation": "coordinate_model_text_v1_size_bounded",
    }
    if native:
        contract.update({"temperature": None, "reasoning_effort": None,
                         "native_messages_options": native_options,
                         "native_thinking_mapping": "explicit_options_only"})
    artifacts.transcript.append({"role": "runtime", "request_contract": contract})
    missing_submission_notices = 0
    limit = min(50, max(0, int(cfg.max_turns)))
    for _ in range(limit):
        remaining = (float(task_deadline_monotonic) - time.monotonic()
                     if task_deadline_monotonic is not None else float("inf"))
        if remaining <= 0:
            _chat_stop(artifacts, candidate_probe_session, "task_deadline_exhausted", limited=True)
        provider_timeout = float(env.get("DF_PROCESSING_SDK_PROVIDER_TIMEOUT_SEC")
                                 or os.getenv("DF_PROCESSING_SDK_PROVIDER_TIMEOUT_SEC", "300"))
        timeout = min(remaining, provider_timeout if provider_timeout > 0 else 300)
        artifacts.num_turns += 1  # Attempts, not only successful responses.
        try:
            request_args = dict(base_url=provider_base_url_from_env(env), api_key=provider_key_from_env(env),
                model=cfg.model_name, messages=messages, tools=wire_tools,
                timeout_sec=timeout, max_tokens=cfg.chat_max_output_tokens)
            if native:
                returned = await asyncio.to_thread(call_anthropic_compatible_messages,
                                                   **request_args, options=native_options)
            else:
                returned = await asyncio.to_thread(call_openai_compatible_chat,
                    **request_args, temperature=cfg.chat_temperature, reasoning_effort=cfg.chat_reasoning_effort)
        except ChatProviderError as exc:
            _chat_stop(artifacts, candidate_probe_session, exc.code,
                       origin="harness" if exc.code == "local_provider_protocol_mismatch" else "provider",
                       limited=exc.code in {"model_call_limit_reached", "token_cost_reservation_insufficient",
                           "token_cost_limit_reached", "token_cost_accounting_incomplete",
                           "token_cost_reservation_assumption_exceeded"},
                       evidence={"http_status": exc.status, "model_request_attempt": artifacts.num_turns})
        artifacts.duration_ms += returned.duration_ms
        total = chat_usage_token_total(returned.usage)
        artifacts.transcript.append({
            "role": "assistant", "message": returned.message,
            "usage": dict(returned.usage), "response_id": returned.response_id,
            "finish_reason": returned.finish_reason,
            "provider_duration_ms": returned.duration_ms,
        })
        if total is None:
            artifacts.usage["accounting_complete"] = False
            _chat_stop(artifacts, candidate_probe_session, "provider_usage_unavailable")
        # Aggregated totals are non-overlapping. Raw provider usage stays in
        # the transcript; cache fields are never inferred from prompt tokens.
        artifacts.usage["total_tokens"] = int(artifacts.usage.get("total_tokens", 0)) + total
        artifacts.usage["accounting_complete"] = True
        if cfg.task_budget_tokens and artifacts.usage["total_tokens"] > cfg.task_budget_tokens:
            _chat_stop(artifacts, candidate_probe_session, "task_token_limit_reached", limited=True)
        if returned.finish_reason in {"length", "max_tokens", "content_filter"}:
            _chat_stop(artifacts, candidate_probe_session, "provider_response_incomplete",
                       evidence={"finish_reason": returned.finish_reason})
        message = returned.message
        calls = message.get("tool_calls") or []
        messages.append(message)
        if not calls:
            artifacts.final_text = str(message.get("content") or "")
            # One factual completion notice, not a new session or a demand for
            # plans/JSON/review. Repeated prose is a genuine no-submit failure.
            missing_submission_notices += 1
            if missing_submission_notices > 1:
                artifacts.parse_error = "model_ended_without_explicit_submission"
                _record_candidate_probe_usage(artifacts, candidate_probe_session)
                return SDKProcessingPayload(summary=artifacts.final_text, final_script=""), artifacts
            messages.append({"role": "user", "content":
                "No output has been submitted. Continue with tools if needed, or explicitly "
                "submit your intended saved result with submit_candidate/run_python(mode='finish')."})
            continue
        if len(calls) > 16:
            _chat_stop(artifacts, candidate_probe_session, "invalid_tool_call_batch")
        ids = []
        for call in calls:
            function = call.get("function") if isinstance(call, dict) else None
            if (not isinstance(call, dict) or call.get("type") != "function"
                    or not isinstance(call.get("id"), str) or not call["id"]
                    or not isinstance(function, dict) or not isinstance(function.get("name"), str)
                    or not isinstance(function.get("arguments"), str)):
                _chat_stop(artifacts, candidate_probe_session, "malformed_tool_call")
            ids.append(call["id"])
        if len(ids) != len(set(ids)):
            _chat_stop(artifacts, candidate_probe_session, "duplicate_tool_call_id")
        for call in calls:
            if task_deadline_monotonic is not None and time.monotonic() >= task_deadline_monotonic:
                _chat_stop(artifacts, candidate_probe_session, "task_deadline_exhausted", limited=True)
            name, raw = call["function"]["name"], call["function"]["arguments"]
            raw_tool_text = None
            try:
                arguments = _chat_json_arguments(raw)
            except (ValueError, TypeError):
                arguments = None
            artifacts.tool_calls.append({"name": name, "tool_call_id": call["id"],
                                         "input": arguments if arguments is not None else raw})
            if arguments is None:
                text = '{"error":{"code":"invalid_json_arguments","message":"Use one valid JSON object with unique keys and finite values."}}'
            elif name not in by_name:
                text = '{"error":{"code":"unknown_tool","message":"Use a registered tool name from the supplied schema."}}'
            else:
                started = time.perf_counter()
                non_delivery, completion_error = (
                    _chat_non_delivery_payload(arguments) if name == "submit_candidate" else (None, "")
                )
                if non_delivery is not None:
                    artifacts.completion_action = SDKCompletionAction(
                        kind=non_delivery.completion_status, selection_origin="model")
                    artifacts.transcript.append({"role": "tool", "name": name,
                        "tool_call_id": call["id"], "text": json.dumps({
                            "completion_status": non_delivery.completion_status,
                            "terminal": True, "artifacts_submitted": False,
                        })})
                    _record_candidate_probe_usage(artifacts, candidate_probe_session)
                    return non_delivery, artifacts
                if completion_error:
                    text = json.dumps({"error": {"code": "invalid_completion", "message": completion_error}})
                    messages.append({"role": "tool", "tool_call_id": call["id"], "content": text})
                    artifacts.transcript.append({"role": "tool", "name": name,
                                                "tool_call_id": call["id"], "text": text})
                    continue
                try:
                    response = await by_name[name].handler(arguments)
                    raw_tool_text = _chat_tool_text(response)
                except Exception as exc:
                    # Handler bugs are harness faults, never invalid_request
                    # feedback that induces the model to rewrite valid code.
                    _chat_stop(artifacts, candidate_probe_session, "tool_handler_failed", origin="harness",
                               evidence={"tool": name, "exception_type": type(exc).__name__})
                # _chat_stop raises ProcessingRuntimePause: failed handlers never
                # reach here with raw_tool_text=None or append it to model history.
                text = raw_tool_text
                try:
                    text = error_model_text(raw_tool_text)
                    if name in {"inspect_table", "read_observation", "run_python", "recalculate_candidate"}:
                        text = coordinate_model_text(text)
                        text = continuation_model_text(text)
                except Exception as exc:
                    # A presentation failure never invalidates an execution.
                    text = raw_tool_text
                    artifacts.transcript.append({"role": "runtime", "tool": name,
                        "presentation_fallback": "original_complete_tool_text",
                        "exception_type": type(exc).__name__})
                artifacts.transcript.append({"role": "runtime", "tool": name,
                                             "local_tool_seconds": time.perf_counter() - started})
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": text})
            entry = {"role": "tool", "name": name,
                     "tool_call_id": call["id"], "text": text}
            if raw_tool_text is not None and raw_tool_text != text:
                entry["source_text"] = raw_tool_text  # Private audit, NOT provider history.
                entry["presentation"] = "direct_model_text_v2"
            artifacts.transcript.append(entry)
            event = candidate_probe_session.pending_submission()
            if event:
                payload = _materialize_persisted_submission_event(event, artifacts)
                if payload is None:
                    _chat_stop(artifacts, candidate_probe_session, "invalid_persisted_submission", origin="harness")
                _record_candidate_probe_usage(artifacts, candidate_probe_session)
                return payload, artifacts
            control = candidate_probe_session.pending_control_event
            if control:
                _record_candidate_probe_usage(artifacts, candidate_probe_session)
                artifacts.runtime_control_event = dict(control)
                raise ProcessingRuntimePause({**control, "sdk_usage": dict(artifacts.usage),
                                              "transcript": list(artifacts.transcript),
                                              "candidate_probe_report": dict(artifacts.candidate_probe_report)})
    _chat_stop(artifacts, candidate_probe_session, "model_call_limit_reached", limited=True)


async def run_processing_orchestrator(
    *,
    workspace_root: str | Path,
    cfg: SDKProcessingConfig,
    env: dict[str, str],
    settings: str | None,
    setting_sources: list[str] | None,
    task_objective: str,
    score_rule: str,
    workspace_manifest: list[dict[str, Any]],
    workbook_task_contract: dict[str, Any],
    data_profiling: dict[str, Any],
    output_artifact_contract: dict[str, Any] | None = None,
    tabular_ir: dict[str, Any] | None = None,
    optimizer_plan: dict[str, Any] | None = None,
    repair_context: dict[str, Any] | None = None,
    task_deadline_monotonic: float | None = None,
    **kwargs: Any,  # Accept but ignore extra kwargs (e.g., effort from Best-of-N diversity)
) -> tuple[SDKProcessingPayload, SDKProcessingArtifacts]:
    if cfg.provider_protocol in {"openai_chat", "anthropic_messages_direct"}:
        surface = env.get("DF_PROCESSING_SDK_TOOL_SURFACE") or os.getenv("DF_PROCESSING_SDK_TOOL_SURFACE", "core")
        if surface != "core" or cfg.explicit_subagent_prepass or cfg.best_of_n != 1:
            raise ValueError("Direct provider loop requires the core single-model tool surface")
        if not cfg.candidate_probe_enabled or cfg.candidate_probe_max_executions <= 0:
            raise ValueError("Direct provider loop requires an execution/submission owner")
        if cfg.max_budget_usd:
            raise ValueError("Direct provider dollar guards require caller-side provider admission; no vendor price is assumed")
    prompt_payload = _build_prompt_payload(
        task_objective=task_objective,
        score_rule=score_rule,
        workspace_manifest=workspace_manifest,
        workbook_task_contract=workbook_task_contract,
        data_profiling=data_profiling,
        output_artifact_contract=output_artifact_contract,
        tabular_ir=tabular_ir,
        optimizer_plan=optimizer_plan,
        repair_context=repair_context,
    )
    artifacts = SDKProcessingArtifacts()
    explicit_reports = await _run_explicit_subagent_prepasses(
        workspace_root=workspace_root,
        cfg=cfg,
        env=env,
        settings=settings,
        setting_sources=setting_sources,
        prompt_payload=prompt_payload,
        artifacts=artifacts,
    )
    if explicit_reports:
        prompt_payload["explicit_subagent_reports"] = explicit_reports
        artifacts.transcript.append(
            {
                "role": "runtime",
                "text": f"explicit SDK subagent prepasses completed: {[item['agent'] for item in explicit_reports]}",
            }
        )
    prompt = _format_prompt_payload(prompt_payload)
    if repair_context:
        prompt = (
            _build_runtime_repair_prompt(repair_context)
            + "\n\nPublic task payload and public evidence for this repair:\n"
            + prompt
        )
    graph_session = OperationGraphSession(
        public_task=task_objective,
        workbook_entities=_collect_public_entities(prompt_payload),
    )
    candidate_probe_session = None
    remaining_task_seconds = (
        max(0.0, float(task_deadline_monotonic) - time.monotonic())
        if task_deadline_monotonic is not None
        else float("inf")
    )
    if remaining_task_seconds <= 0:
        raise TimeoutError("task total deadline exhausted before provider session")
    # Direct callers of the orchestrator (including offline/unit integrations)
    # may omit a task deadline.  Do not pass ``inf`` through ``int``: that
    # would turn the optional deadline into an unrelated OverflowError.  In
    # that mode the per-session SDK timeout remains the governing limit.
    remaining_task_limit = (
        max(1, int(remaining_task_seconds))
        if task_deadline_monotonic is not None
        else max(1, cfg.execution_timeout_sec)
    )
    if cfg.candidate_probe_enabled and cfg.candidate_probe_max_executions > 0:
        workspace_path = Path(workspace_root).resolve()
        candidate_probe_session = CandidateProbeSession(
            workspace_root=workspace_path,
            probe_root=_candidate_probe_root(workspace_path),
            max_executions=cfg.candidate_probe_max_executions,
            timeout_sec=min(
                max(1, cfg.candidate_probe_timeout_sec),
                max(1, cfg.execution_timeout_sec),
                remaining_task_limit,
            ),
            total_timeout_sec=min(
                max(1, cfg.execution_timeout_sec),
                remaining_task_limit,
            ),
            task_deadline_monotonic=task_deadline_monotonic,
            public_task=task_objective,
            excel_recalculation_mode=cfg.excel_recalculation_mode,
            excel_executable=cfg.excel_executable,
        )
        candidate_probe_session.configure_harness_write_hints(
            _collect_harness_write_hints(data_profiling)
        )
        setattr(artifacts, "_candidate_probe_session", candidate_probe_session)
        persisted_submission = candidate_probe_session.pending_submission()
        if persisted_submission:
            resumed = _materialize_persisted_submission_event(
                persisted_submission,
                artifacts,
            )
            if resumed is not None:
                artifacts.final_text = ""
                _record_candidate_probe_usage(artifacts, candidate_probe_session)
                return resumed, artifacts
    activity_tracker = SimpleNamespace(active_tool_calls=0)
    setattr(artifacts, "_tool_activity_tracker", activity_tracker)
    if cfg.provider_protocol in {"openai_chat", "anthropic_messages_direct"}:
        return await _run_chat_orchestrator(
            workspace_root=workspace_root, cfg=cfg, env=env, prompt=prompt,
            artifacts=artifacts, graph_session=graph_session,
            candidate_probe_session=candidate_probe_session,
            activity_tracker=activity_tracker,
            task_deadline_monotonic=task_deadline_monotonic,
        )
    options = _build_options(
        workspace_root=workspace_root,
        cfg=cfg,
        env=env,
        settings=settings,
        setting_sources=setting_sources,
        operation_graph_session=graph_session,
        candidate_probe_session=candidate_probe_session,
        activity_tracker=activity_tracker,
    )
    async with ClaudeSDKClient(options=options) as client:
        if candidate_probe_session is not None:
            # Stop before the terminal tool returns to the CLI, not after a
            # later stream message (which may follow another billed request).
            # CLI bare mode disables PostToolUse hooks, so use SDK control.
            candidate_probe_session._on_explicit_submission = client.interrupt
        try:
            last_text, result = await _query_and_drain_with_provider_retry(
                client,
                prompt,
                artifacts,
            )
        except ProcessingRuntimeSubmission as stop:
            submission_payload = _materialize_persisted_submission_event(
                stop.submission_event,
                artifacts,
            )
            if submission_payload is None:
                raise RuntimeError(
                    "validated submission event could not be materialized"
                )
            artifacts.final_text = ""
            _record_candidate_probe_usage(artifacts, candidate_probe_session)
            return submission_payload, artifacts
        except Exception as exc:
            if not _is_transient_provider_exception(exc):
                raise
            recovered = _recover_incomplete_session_candidate(
                session=candidate_probe_session,
                artifacts=artifacts,
                recovery_trigger="provider_interruption_before_model_completion",
            )
            if recovered is None:
                raise
            artifacts.parse_error = "provider interrupted before model completion"
            _record_candidate_probe_usage(artifacts, candidate_probe_session)
            return recovered, artifacts
        artifacts.final_text = last_text
        _merge_result_usage(artifacts, result)
        _stop_incomplete_result(result, artifacts, candidate_probe_session)
        if _is_transient_provider_text(last_text):
            recovered = _recover_incomplete_session_candidate(
                session=candidate_probe_session,
                artifacts=artifacts,
                recovery_trigger="provider_error_text_before_model_completion",
            )
            if recovered is not None:
                artifacts.parse_error = "provider failed before model completion"
                _record_candidate_probe_usage(artifacts, candidate_probe_session)
                return recovered, artifacts
        _raise_if_transient_provider_text(last_text)
        parsed, parse_report = _try_parse_payload_with_report(last_text)
        parse_report["stage"] = "initial"
        artifacts.payload_parse_reports.append(parse_report)
        artifacts.transcript.append(
            {
                "role": "runtime",
                "text": "payload parse completed for initial orchestrator response",
                "payload_parse_report": parse_report,
            }
        )
        if parsed is not None:
            parsed = _attach_validated_operation_graph(
                parsed,
                prompt_payload=prompt_payload,
                parse_report=parse_report,
                graph_session=graph_session,
            )
            parsed = await _confirm_probed_final_script(
                client=client,
                payload=parsed,
                artifacts=artifacts,
                session=candidate_probe_session,
                prompt_payload=prompt_payload,
                graph_session=graph_session,
            )
            _record_candidate_probe_usage(artifacts, candidate_probe_session)
            return parsed, artifacts

        artifacts.repaired = True
        compact_repair_context = _compact_repair_context_for_prompt(repair_context or {})
        candidate_ids = tuple(
            str(item.get("candidate_id") or "")
            for item in (candidate_probe_session.executions if candidate_probe_session else [])
            if str(item.get("candidate_id") or "")
        )
        if candidate_ids or _should_use_python_only_format_repair(parse_report, last_text):
            repair_prompt = _build_python_only_format_repair_prompt(
                parse_report,
                candidate_ids=candidate_ids,
            )
        else:
            repair_prompt = _build_runtime_repair_prompt(repair_context)
        logger.info("sdk_processing first parse failed; issuing repair prompt")
        try:
            repair_text, repair_result = await _query_and_drain_with_provider_retry(
                client,
                repair_prompt,
                artifacts,
            )
        except ProcessingRuntimeSubmission as stop:
            # Same terminal-signal rule as the initial query (see the handler on
            # the first _query_and_drain_with_provider_retry call).  A validated
            # model submission is a SUCCESS that arrived during the format-repair
            # turn; letting it escape here failed the whole task with no
            # artifact.  Historical case: Debugging/06_04.
            submission_payload = _materialize_persisted_submission_event(
                stop.submission_event,
                artifacts,
            )
            if submission_payload is None:
                raise RuntimeError(
                    "validated submission event could not be materialized"
                )
            artifacts.final_text = ""
            _record_candidate_probe_usage(artifacts, candidate_probe_session)
            return submission_payload, artifacts
        except Exception as exc:
            if not _is_transient_provider_exception(exc):
                raise
            recovered = _recover_incomplete_session_candidate(
                session=candidate_probe_session,
                artifacts=artifacts,
                recovery_trigger="provider_interruption_during_format_repair",
            )
            if recovered is None:
                raise
            artifacts.parse_error = "provider interrupted during completion-format repair"
            _record_candidate_probe_usage(artifacts, candidate_probe_session)
            return recovered, artifacts
        artifacts.final_text = repair_text
        _merge_result_usage(artifacts, repair_result)
        _stop_incomplete_result(repair_result, artifacts, candidate_probe_session)
        if _is_transient_provider_text(artifacts.final_text):
            recovered = _recover_incomplete_session_candidate(
                session=candidate_probe_session,
                artifacts=artifacts,
                recovery_trigger="provider_error_text_during_format_repair",
            )
            if recovered is not None:
                artifacts.parse_error = "provider failed during completion-format repair"
                _record_candidate_probe_usage(artifacts, candidate_probe_session)
                return recovered, artifacts
        _raise_if_transient_provider_text(artifacts.final_text)
        parsed, parse_report = _try_parse_payload_with_report(artifacts.final_text)
        parse_report["stage"] = "format_repair"
        artifacts.payload_parse_reports.append(parse_report)
        artifacts.transcript.append(
            {
                "role": "runtime",
                "text": "payload parse completed for format-repair response",
                "payload_parse_report": parse_report,
            }
        )
        if parsed is not None:
            parsed = _attach_validated_operation_graph(
                parsed,
                prompt_payload=prompt_payload,
                parse_report=parse_report,
                graph_session=graph_session,
            )
            parsed = await _confirm_probed_final_script(
                client=client,
                payload=parsed,
                artifacts=artifacts,
                session=candidate_probe_session,
                prompt_payload=prompt_payload,
                graph_session=graph_session,
            )
            _record_candidate_probe_usage(artifacts, candidate_probe_session)
            return parsed, artifacts

        candidate_ids = tuple(
            str(item.get("candidate_id") or "")
            for item in (candidate_probe_session.executions if candidate_probe_session else [])
            if str(item.get("candidate_id") or "")
        )
        if candidate_ids or _should_use_python_only_format_repair(parse_report, artifacts.final_text):
            logger.info("sdk_processing format repair still lacked code; issuing strict python-only protocol repair")
            strict_repair_prompt = _build_python_only_format_repair_prompt(
                parse_report,
                strict_retry=True,
                candidate_ids=candidate_ids,
            )
            try:
                strict_text, strict_result = await _query_and_drain_with_provider_retry(
                    client,
                    strict_repair_prompt,
                    artifacts,
                )
            except ProcessingRuntimeSubmission as stop:
                # Third and last terminal exit.  The strict python-only repair
                # query can also receive a validated submission; it must be
                # published rather than raised.
                submission_payload = _materialize_persisted_submission_event(
                    stop.submission_event,
                    artifacts,
                )
                if submission_payload is None:
                    raise RuntimeError(
                        "validated submission event could not be materialized"
                    )
                artifacts.final_text = ""
                _record_candidate_probe_usage(artifacts, candidate_probe_session)
                return submission_payload, artifacts
            except Exception as exc:
                if not _is_transient_provider_exception(exc):
                    raise
                recovered = _recover_incomplete_session_candidate(
                    session=candidate_probe_session,
                    artifacts=artifacts,
                    recovery_trigger="provider_interruption_during_strict_format_repair",
                )
                if recovered is None:
                    raise
                artifacts.parse_error = "provider interrupted during strict format repair"
                _record_candidate_probe_usage(artifacts, candidate_probe_session)
                return recovered, artifacts
            artifacts.final_text = strict_text
            _merge_result_usage(artifacts, strict_result)
            _stop_incomplete_result(strict_result, artifacts, candidate_probe_session)
            if _is_transient_provider_text(artifacts.final_text):
                recovered = _recover_incomplete_session_candidate(
                    session=candidate_probe_session,
                    artifacts=artifacts,
                    recovery_trigger="provider_error_text_during_strict_format_repair",
                )
                if recovered is not None:
                    artifacts.parse_error = "provider failed during strict format repair"
                    _record_candidate_probe_usage(artifacts, candidate_probe_session)
                    return recovered, artifacts
            _raise_if_transient_provider_text(artifacts.final_text)
            parsed, strict_parse_report = _try_parse_payload_with_report(artifacts.final_text)
            strict_parse_report["stage"] = "strict_python_only_format_repair"
            artifacts.payload_parse_reports.append(strict_parse_report)
            artifacts.transcript.append(
                {
                    "role": "runtime",
                    "text": "payload parse completed for strict python-only format-repair response",
                    "payload_parse_report": strict_parse_report,
                }
            )
            if parsed is not None:
                parsed = _attach_validated_operation_graph(
                    parsed,
                    prompt_payload=prompt_payload,
                    parse_report=strict_parse_report,
                    graph_session=graph_session,
                )
                parsed = await _confirm_probed_final_script(
                    client=client,
                    payload=parsed,
                    artifacts=artifacts,
                    session=candidate_probe_session,
                    prompt_payload=prompt_payload,
                    graph_session=graph_session,
                )
                _record_candidate_probe_usage(artifacts, candidate_probe_session)
                return parsed, artifacts

    artifacts.parse_error = "could not parse orchestrator json payload"
    recovered = _recover_incomplete_session_candidate(
        session=candidate_probe_session,
        artifacts=artifacts,
        recovery_trigger="model_session_ended_without_parseable_completion",
    )
    if recovered is not None:
        _record_candidate_probe_usage(artifacts, candidate_probe_session)
        return recovered, artifacts
    _record_candidate_probe_usage(artifacts, candidate_probe_session)
    return SDKProcessingPayload(summary=artifacts.final_text[:2000]), artifacts
