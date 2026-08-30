from __future__ import annotations

import ast
import json
import logging
import re
import asyncio
import os
import copy
import hashlib
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient
from claude_agent_sdk.types import AssistantMessage, ResultMessage, TextBlock, ToolUseBlock
from ..runtime.agent_selection import (
    select_agent_definitions,
    select_disallowed_tools,
    select_orchestrator_system_prompt,
)

from ..runtime.config import SDKProcessingConfig
from ..runtime.candidate_probe import CandidateProbeSession
from ..memory.experience_replay import build_experience_replay
from ..runtime.models import SDKProcessingPayload
from ..runtime.operation_graph import (
    OperationGraphSession,
    validate_operation_graph,
)
from ..runtime.model_router import (
    call_openai_compatible_text,
    is_openai_compatible_model,
    provider_base_url_from_env,
    provider_key_from_env,
)
from ..runtime.tabular_ir import build_tabular_ir
from ..runtime.tabular_optimizer import build_tabular_optimizer_plan
from ..prompts.system_prompts import (
    CSV_RULE_BINDER_SYSTEM,
    CSV_NUMERIC_ORDER_REVIEWER_SYSTEM,
    CSV_SCHEMA_PROJECTOR_SYSTEM,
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

logger = logging.getLogger(__name__)
_PROJECT_ROOT = Path(__file__).resolve().parents[2]

_FENCE_RE = re.compile(r"```json\s*(\{.*?\})\s*```", re.DOTALL)
_LOOSE_RE = re.compile(r"(\{.*\"final_script\".*\})", re.DOTALL)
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
    for field_name in ("self_checks", "assumptions", "output_files"):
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
        and ("to_csv" in lowered or "save(" in lowered)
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
        if other.parse_error:
            self.parse_error = other.parse_error
        for key, value in (other.usage or {}).items():
            if isinstance(value, (int, float)):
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
            try:
                parsed = SDKProcessingPayload.model_validate(_normalize_payload_for_schema(payload))
            except Exception as exc:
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
            if not str(parsed.final_script or "").strip():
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
    lowered = (text or "").lower()
    if any(pattern in lowered for pattern in _NON_RETRYABLE_PROVIDER_PATTERNS):
        return False
    return any(pattern.lower() in lowered for pattern in _TRANSIENT_PROVIDER_PATTERNS)


def _is_transient_provider_exception(exc: BaseException) -> bool:
    return _is_transient_provider_text(f"{type(exc).__name__}: {exc}")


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
    """Collect r5.2 workbook locator hypotheses without promoting their authority.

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
            sheet_name = str(sheet.get("sheet") or "").strip()
            if not sheet_name:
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
                            "source": "r5.2_profile_region",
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
                            "source": "r5.2_task_label_anchor",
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
    resolved_ir = tabular_ir or build_tabular_ir(
        task_objective=task_objective,
        workspace_manifest=workspace_manifest,
        data_profiling=data_profiling,
        workbook_task_contract=workbook_task_contract,
    )
    resolved_optimizer = optimizer_plan or build_tabular_optimizer_plan(
        task_objective=task_objective,
        data_profiling=data_profiling,
        tabular_ir=resolved_ir,
    )
    payload: dict[str, Any] = {
        "task_objective": task_objective,
        "workspace_manifest": workspace_manifest,
        "workbook_task_contract": workbook_task_contract,
        "data_profiling": data_profiling,
        "output_artifact_contract": _compact_output_artifact_contract(
            output_artifact_contract
        ),
        "public_contracts": _extract_public_contracts(
            task_objective=task_objective,
            data_profiling=data_profiling,
        ),
        "tabular_ir": resolved_ir,
        "tabular_optimizer_plan": resolved_optimizer,
        # Compatibility alias for older compact-prompt and diagnostics readers.
        "query_optimizer_plan": resolved_optimizer,
        "experience_replay": build_experience_replay(
            task_objective=task_objective,
            workspace_manifest=workspace_manifest,
            workbook_task_contract=workbook_task_contract,
            data_profiling=data_profiling,
            runtime_phase="repair" if repair_context else "initial",
        ),
    }
    if repair_context:
        payload["repair_context"] = _compact_repair_context_for_prompt(repair_context)
    if _env_flag("DF_PROCESSING_SDK_ULTRA_COMPACT_PROMPT"):
        return _compact_prompt_payload(payload)
    return payload


def _format_prompt_payload(payload: dict[str, Any]) -> str:
    prompt_payload = _prompt_safe_payload(payload)
    memory_header = _format_initial_memory_header(prompt_payload)
    if _env_flag("DF_PROCESSING_SDK_ULTRA_COMPACT_PROMPT"):
        return (
            "Solve this public DataFlow-Table task and return final JSON with a complete runnable `final_script` now.\n"
            "Do not answer with future-intent prose such as 'I will inspect/profile first'. "
            "If tool inspection is unavailable or turn budget is tight, use the supplied public profile/task text and write the script with assertions.\n"
            + (memory_header + "\n" if memory_header else "")
            + json.dumps(prompt_payload, ensure_ascii=False, separators=(",", ":"), default=str)
        )
    return (
        "Solve this DataFlow-Table processing task using the provided public workspace files and SDK tools.\n"
        "Use the lightest sound route: solve directly when the task and write scope are clear; use the operation-graph "
        "tool only when ambiguity, multiple dependent stages, risky joins, or complex formulas materially benefit from it. "
        "Use the one-shot candidate execution probe only when seeing real output materially reduces uncertainty; skip it "
        "for straightforward work. Mark unresolved semantics instead of guessing.\n"
        "Before a potentially expanding join, inspect public key cardinality and add a bounded resource check.\n\n"
        "One-shot output requirement: the final response must contain one complete runnable Python `final_script`. "
        "Do not answer with a profiling request, future plan, or promise to inspect later; use the supplied public profile if further tool calls are unavailable.\n\n"
        + (memory_header + "\n" if memory_header else "")
        + json.dumps(prompt_payload, ensure_ascii=False, separators=(",", ":"), default=str)
    )


def _prompt_safe_payload(payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {}
    # Ultra-compact payloads are already structurally reduced.
    if "data_profile" in payload and "data_profiling" not in payload:
        return payload
    compact = dict(payload)
    compact["workspace_manifest"] = _compact_workspace_manifest(payload.get("workspace_manifest"))
    compact["data_profiling"] = _compact_data_profile(payload.get("data_profiling"))
    compact["public_contracts"] = _compact_public_contracts(payload.get("public_contracts"))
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
        "workspace_manifest": _compact_workspace_manifest(payload.get("workspace_manifest")),
        "data_profile": _compact_data_profile(payload.get("data_profiling")),
        "public_contracts": _compact_public_contracts(payload.get("public_contracts")),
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


def _extract_public_contracts(*, task_objective: str, data_profiling: dict[str, Any]) -> dict[str, Any]:
    """Extract small public-only contracts that generation can check mechanically.

    This is deliberately narrower than a full planner. It converts high-confidence
    public wording that names join fields into a compact contract the code writer
    and critic can compare against AST merge keys.
    """

    join_key_contracts = _extract_public_join_key_contracts(task_objective)
    table_shapes: list[dict[str, Any]] = []
    profiles = data_profiling.get("inputs") if isinstance(data_profiling, dict) else []
    profile_items = profiles if isinstance(profiles, list) else []
    for profile in profile_items:
        if not isinstance(profile, dict):
            continue
        columns = [str(column) for column in profile.get("columns") or []]
        table_shapes.append(
            {
                "name": Path(str(profile.get("path") or "")).name,
                "columns": columns[:40],
                "shape": profile.get("shape"),
            }
        )
    return {
        "schema_version": "dataflow.sdk_public_contracts.v1",
        "join_key_contracts": join_key_contracts,
        "table_shapes": table_shapes[:12],
    }


def _compact_public_contracts(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    contracts: dict[str, Any] = {"schema_version": value.get("schema_version") or "dataflow.sdk_public_contracts.v1"}
    join_contracts = value.get("join_key_contracts")
    if isinstance(join_contracts, list) and join_contracts:
        contracts["join_key_contracts"] = join_contracts[:8]
    table_shapes = value.get("table_shapes")
    if isinstance(table_shapes, list) and table_shapes:
        contracts["table_shapes"] = table_shapes[:8]
    optimizer = value.get("join_optimizer_plan")
    if isinstance(optimizer, dict) and optimizer:
        contracts["join_optimizer_plan"] = optimizer
    return contracts


def _extract_public_join_key_contracts(task_objective: str) -> list[dict[str, Any]]:
    contracts: list[dict[str, Any]] = []
    seen: set[str] = set()
    patterns = [
        r"\b(?:join(?:ing)?|merge|merging)\s+on\s+the\s+([A-Za-z_][A-Za-z0-9_. ]{0,80}?)\s+field\b",
        r"\b(?:join(?:ing)?|merge|merging)\s+on\s+([A-Za-z_][A-Za-z0-9_. ]{0,80}?)(?:\.|,|;|\n|$)",
        r"\b(?:join(?:ing)?|merge|merging)\b[^.\n;]{0,240}?\bon\s+([A-Za-z_][A-Za-z0-9_. ]{0,80}?)(?:\s+field\b|\.|,|;|\n|$)",
    ]
    for pattern in patterns:
        for match in re.finditer(pattern, task_objective or "", flags=re.IGNORECASE):
            key = match.group(1).strip(" '\"`.:;")
            if not key or re.search(r"\b(?:and|,|/)\b", key, flags=re.IGNORECASE):
                continue
            normalized = _normalize_public_contract_key(key)
            if not normalized or normalized in seen:
                continue
            seen.add(normalized)
            contracts.append(
                {
                    "kind": "explicit_single_key_join",
                    "public_phrase": match.group(0).strip(),
                    "public_key": key,
                    "required_code_keys": [key],
                    "deny_extra_keys": True,
                    "self_check_format": f"MERGE_LEDGER: public_key={key}; code_keys=[{key}]; extra_keys=[]",
                }
            )
    return contracts


def _normalize_public_contract_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(value or "").strip().lower()).strip("_")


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
                "evidence": item.get("evidence") if isinstance(item.get("evidence"), dict) else {},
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
    return {
        "schema_version": "dataflow.processing.compact_evidence_repair_context.v1",
        "execution_error": str(value.get("execution_error") or "")[:2400],
        "failure_trace": (
            value.get("failure_trace") if isinstance(value.get("failure_trace"), dict) else {}
        ),
        "authorized_failures": compact_failures[:12],
        "repair_target": (
            value.get("repair_target") if isinstance(value.get("repair_target"), dict) else {}
        ),
        "operation_graph_validation": {
            "structurally_valid": graph_validation.get("structurally_valid"),
            "grounded": graph_validation.get("grounded"),
            "issues": list(graph_validation.get("issues") or [])[:8],
        },
        "formula_validation": {
            "hard_issues": list(formula_validation.get("hard_issues") or [])[:8],
            "repair_issues": list(formula_validation.get("repair_issues") or [])[:8],
        },
        "workbook_artifact_diff": {
            "hard_issues": list(workbook_artifact_diff.get("hard_issues") or [])[:8],
            "repair_issues": list(workbook_artifact_diff.get("repair_issues") or [])[:8],
        },
        "public_evidence": (
            value.get("public_evidence") if isinstance(value.get("public_evidence"), dict) else {}
        ),
        "previous_candidate": {
            "attempt_index": previous_candidate.get("attempt_index"),
            "payload_summary": str(previous_candidate.get("payload_summary") or "")[:800],
            "accepted_for_runtime": previous_candidate.get("accepted_for_runtime"),
            "previous_code_excerpt": str(value.get("previous_code_excerpt") or "")[:16000],
        },
        "policy": list(value.get("policy") or [])[:8],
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
        return _compact_json(value, max_chars=3000)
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
    relationships = [
        item
        for item in value.get("cross_table_relationships") or []
        if isinstance(item, dict)
    ]
    semantic_contracts = [
        _compact_workbook_semantic_contract(item)
        for item in value.get("workbook_semantic_contracts") or []
        if isinstance(item, dict)
    ]
    return {
        "schema_version": value.get("schema_version"),
        "inputs": compact_inputs,
        "cross_table_relationships": relationships[:24],
        **(
            {"workbook_semantic_contracts": semantic_contracts[:4]}
            if semantic_contracts
            else {}
        ),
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
    # Both producers enforce a serialized profile budget. Keep their structured
    # fields intact so a target range does not turn into an unusable truncated
    # JSON prefix in the model prompt. The v2 profile is the production default;
    # dropping it would leave the model with only an input filename.
    sheets = [
        _model_visible_workbook_sheet(sheet)
        for sheet in profile.get("sheets") or []
        if isinstance(sheet, dict)
    ]
    search_hint_policy = dict(profile.get("target_candidate_policy") or {})
    if search_hint_policy:
        search_hint_policy.update(
            {
                "status": "search_hints_only",
                "authority": "advisory",
                "requirement": (
                    "inspect and verify each suggested range against the public task and "
                    "current workbook before writing; search hints never authorize mutation"
                ),
            }
        )
    profile_policy = dict(profile.get("profile_policy") or {})
    if "candidate_regions_are_binding" in profile_policy:
        profile_policy.pop("candidate_regions_are_binding", None)
        profile_policy["search_hints_are_binding"] = False
    return {
        "schema_version": schema_version,
        "workbook_type": profile.get("workbook_type"),
        "sheet_count": profile.get("sheet_count"),
        "active_sheet": profile.get("active_sheet"),
        "sheet_catalog": profile.get("sheet_catalog") or [],
        "task_mentioned_sheets": profile.get("task_mentioned_sheets") or [],
        "sheets": sheets,
        "omitted_sheet_count": profile.get("omitted_sheet_count") or 0,
        "workbook_named_ranges": profile.get("workbook_named_ranges") or [],
        **(
            {"search_hint_policy": search_hint_policy}
            if search_hint_policy
            else {}
        ),
        "preservation_contract": profile.get("preservation_contract") or [],
        "profile_policy": profile_policy,
        "profile_budget": profile.get("profile_budget") or {},
        "sheet_role_policy": profile.get("sheet_role_policy") or {},
    }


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


def _compact_workbook_semantic_contract(value: dict[str, Any]) -> dict[str, Any]:
    """Keep the executable public contract while bounding prompt growth."""

    write_set = [
        {
            key: item.get(key)
            for key in (
                "sheet",
                "a1_range",
                "role",
                "value_kind",
                "unit",
                "allowed_facets",
                "evidence",
                "confidence",
                "binding",
                "label_cell",
                "label",
                "period_axis",
            )
            if item.get(key) not in (None, "", [], {})
        }
        for item in value.get("typed_write_set") or []
        if isinstance(item, dict)
    ]
    source_parameters = [
        {
            key: item.get(key)
            for key in (
                "sheet",
                "a1_range",
                "role",
                "unit",
                "evidence",
                "confidence",
                "label_cell",
                "label",
            )
            if item.get(key) not in (None, "", [], {})
        }
        for item in value.get("source_parameters") or []
        if isinstance(item, dict)
    ]
    formula_proposals = [
        {
            key: item.get(key)
            for key in (
                "sheet",
                "cell",
                "formula",
                "rule",
                "confidence",
                "evidence",
                "source_cells",
                "dependencies",
            )
            if item.get(key) not in (None, "", [], {})
        }
        for item in value.get("formula_proposals") or []
        if isinstance(item, dict)
    ]
    return {
        "schema_version": value.get("schema_version"),
        "source": value.get("source"),
        "operation_family": value.get("operation_family"),
        "operation_capabilities": list(value.get("operation_capabilities") or [])[:12],
        "operation_capability_evidence": [
            dict(item)
            for item in value.get("operation_capability_evidence") or []
            if isinstance(item, dict)
        ][:24],
        "typed_write_set": write_set[:24],
        "source_parameters": source_parameters[:16],
        "formula_proposals": formula_proposals[:32],
        "formula_graph_summary": value.get("formula_graph_summary") or {},
        "formatting_contract": value.get("formatting_contract") or {},
        "output_layout_contract": value.get("output_layout_contract") or {},
        "preservation_contract": value.get("preservation_contract") or {},
        "warnings": list(value.get("warnings") or [])[:16],
    }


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
            "required_names",
            "minimum_count",
            "accepted_extensions",
            "filename_policy",
        )
        if value.get(key) not in (None, "", [], {})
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


def _build_python_only_format_repair_prompt(parse_report: dict[str, Any], *, strict_retry: bool = False) -> str:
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
    return (
        "Your previous answer was rejected by the DataFlow-Table parser before execution.\n"
        f"Parser report: {json.dumps(parse_report, ensure_ascii=False, default=str)}\n\n"
        f"{plan_only_note}"
        f"{retry_note}"
        "This is an output-protocol repair, not a table-semantics repair.\n"
        "Use the same public task, public input evidence, and operation plan already in this SDK session.\n"
        "Do not call tools. Do not explain. Do not return task_contract, operation_plan, or JSON.\n"
        "Do not summarize the task. Do not say what you would do. Emit executable code now.\n"
        "Return exactly one fenced Python block and nothing else:\n\n"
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
) -> ClaudeAgentOptions:
    extra_args: dict[str, str | None] = {}
    if cfg.bare_mode:
        extra_args["bare"] = None
    if _env_flag("DF_PROCESSING_SDK_ULTRA_COMPACT_PROMPT"):
        default_system_prompt = ULTRA_COMPACT_ORCHESTRATOR_SYSTEM
    else:
        default_system_prompt = SHORT_CONTEXT_ORCHESTRATOR_SYSTEM if cfg.short_context_mode else ORCHESTRATOR_SYSTEM
    system_prompt = select_orchestrator_system_prompt(default_system_prompt)
    process_cwd = str(_PROJECT_ROOT.resolve())
    default_agents = {} if cfg.short_context_mode else build_subagents(cfg)
    agents = {} if cfg.short_context_mode else select_agent_definitions(cfg, default_agents)
    thinking, max_thinking_tokens = _thinking_options(cfg)
    effective_setting_sources = [] if cfg.isolate_claude_config and setting_sources is None else setting_sources
    return ClaudeAgentOptions(
        system_prompt=system_prompt,
        model=cfg.model_name,
        fallback_model=cfg.fallback_model,
        mcp_servers={
            "table_processing": build_processing_mcp_server(
                workspace_root,
                operation_graph_session=operation_graph_session,
                candidate_probe_session=candidate_probe_session,
            )
        },
        allowed_tools=list(cfg.allowed_tools),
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
    extra_args: dict[str, str | None] = {}
    if cfg.bare_mode:
        extra_args["bare"] = None
    # Public profile, typed IR, and optimizer plan are already in the prepass
    # prompt. Repeating MCP inspection here multiplies Bun processes under a
    # batch run and can make a specialist spend its whole budget re-profiling.
    # Keep the old tool-enabled behavior available for targeted diagnostics.
    allowed_tools = (
        [tool for tool in cfg.allowed_tools if tool != "Task"]
        if _env_flag("DF_PROCESSING_SDK_PREPASS_TOOLS")
        else []
    )
    process_cwd = str(_PROJECT_ROOT.resolve())
    thinking, max_thinking_tokens = _thinking_options(cfg)
    effective_setting_sources = [] if cfg.isolate_claude_config and setting_sources is None else setting_sources
    return ClaudeAgentOptions(
        system_prompt=system_prompt,
        model=model_name or cfg.model_name,
        fallback_model=cfg.fallback_model,
        mcp_servers={"table_processing": build_processing_mcp_server(workspace_root)},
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
    token = (session_id or uuid.uuid4().hex).replace("-", "")[:8]
    return workspace_path.parent / ".p" / token


def _record_candidate_probe_usage(
    artifacts: SDKProcessingArtifacts,
    session: CandidateProbeSession | None,
) -> None:
    if session is None:
        return
    artifacts.candidate_probe_report = session.report()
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
    else:
        validation = session.validation_for_script(payload.final_script)
    payload.candidate_probe_validation = validation
    return validation


def _candidate_probe_confirmation_prompt(
    validation: dict[str, Any],
    session: CandidateProbeSession,
) -> str:
    latest = session.executions[-1] if session.executions else {}
    artifact_feedback = []
    for artifact in latest.get("artifacts") or []:
        if not isinstance(artifact, dict):
            continue
        workbook_diff = artifact.get("workbook_diff") or {}
        artifact_feedback.append(
            {
                "name": artifact.get("name"),
                "readable": artifact.get("readable"),
                "new_formula_error_cells": list(
                    artifact.get("new_formula_error_cells") or []
                )[:40],
                "preexisting_formula_error_cells": list(
                    artifact.get("preexisting_formula_error_cells") or []
                )[:40],
                "proven_formula_issues": list(
                    workbook_diff.get("proven_formula_issues") or []
                )[:40],
                "formula_pattern_warnings": list(
                    workbook_diff.get("formula_pattern_warnings") or []
                )[:20],
                "preservation_risks": list(
                    workbook_diff.get("preservation_risks") or []
                )[:40],
                "changed_cell_count": workbook_diff.get("changed_cell_count"),
                "value_change_count": workbook_diff.get("value_change_count"),
                "style_change_count": workbook_diff.get("style_change_count"),
                "style_only_change_count": workbook_diff.get(
                    "style_only_change_count"
                ),
                "changed_sheet_summary": list(
                    workbook_diff.get("changed_sheet_summary") or []
                )[:24],
                "changed_cell_samples": list(
                    workbook_diff.get("changed_cells") or []
                )[:20],
            }
        )
    declared_preserve_violations = list(
        latest.get("declared_preserve_violations") or []
    )[:80]
    raw_declared_effect = dict(latest.get("declared_effect_observation") or {})
    declared_effect_observation = {
        **raw_declared_effect,
        "targets": list(raw_declared_effect.get("targets") or [])[:40],
        "grounding_issues": list(
            raw_declared_effect.get("grounding_issues") or []
        )[:40],
        "mismatches": list(raw_declared_effect.get("mismatches") or [])[:40],
    }
    raw_scope_reconciliation = dict(
        latest.get("write_scope_reconciliation") or {}
    )
    write_scope_reconciliation = {
        **raw_scope_reconciliation,
        "allowed_write_envelope": list(
            raw_scope_reconciliation.get("allowed_write_envelope") or []
        )[:80],
        "consensus_ranges": list(
            raw_scope_reconciliation.get("consensus_ranges") or []
        )[:40],
        "harness_hint_reviews": list(
            raw_scope_reconciliation.get("harness_hint_reviews") or []
        )[:80],
        "review_risks": list(
            raw_scope_reconciliation.get("review_risks") or []
        )[:40],
        "issues": list(raw_scope_reconciliation.get("issues") or [])[:80],
    }
    raw_formula_error_obligations = dict(
        latest.get("formula_error_obligations") or {}
    )
    formula_error_obligations = {
        **raw_formula_error_obligations,
        "targets": list(raw_formula_error_obligations.get("targets") or [])[:40],
        "source_error_cells": list(
            raw_formula_error_obligations.get("source_error_cells") or []
        )[:80],
        "resolved_cells": list(
            raw_formula_error_obligations.get("resolved_cells") or []
        )[:80],
        "unresolved_cells": list(
            raw_formula_error_obligations.get("unresolved_cells") or []
        )[:80],
    }
    unresolved_formula_frontiers = list(
        latest.get("unresolved_formula_frontiers") or []
    )[:80]
    pending_observed_risk = any(
        str(item).startswith(
            (
                "preservation_confirmation_required:",
                "formula_frontier_confirmation_required:",
                "scope_review_confirmation_required:",
            )
        )
        for item in latest.get("factual_blockers") or []
    )
    blockers = [str(item) for item in latest.get("factual_blockers") or []]
    declaration_only_blockers = bool(blockers) and all(
        item.startswith(
            (
                "declared_effect_mismatch:",
                "write_scope_reconciliation:",
            )
        )
        for item in blockers
    )
    if pending_observed_risk:
        lineage_instruction = (
            "Inspect the listed preservation, formula-coverage, or model/profile scope-divergence risk. "
            "If the observed edit is accidental, revise only the returned allowed_revision_cells. If and only "
            "if public evidence supports the exact observed transition, call execute_candidate with the exact unchanged script, "
            "the latest base_candidate_id, confirm_observed_risks=true, and a specific revision_reason "
            "quoting that public evidence. For a scope-divergence risk, also pass confirmation_evidence "
            "covering every returned risk cell with either a prior inspect_sheet range or an exact A1 range "
            "quoted from the public task. Returning only a widened write declaration does not close this review."
        )
    elif declaration_only_blockers:
        lineage_instruction = (
            "This is a declaration-versus-artifact contradiction, not proof that the artifact is wrong. "
            "If the observed edit is intentional and supported by the public task or inspection, return the "
            "exact byte-for-byte unchanged final_script with a corrected task_contract.write_targets or "
            "search_hint_decisions declaration; do not call execute_candidate and do not rerun the script. "
            "If the observed edit is accidental, revise the script locally and execute that revision against "
            "the latest candidate_id."
        )
    elif latest:
        lineage_instruction = (
            "Call execute_candidate with the exact complete revised script, set base_candidate_id to the "
            "latest candidate_id, and give a concise revision_reason grounded only in the returned "
            "execution/artifact facts."
        )
    else:
        lineage_instruction = (
            "Call execute_candidate with the exact complete corrected script and omit base_candidate_id."
        )
    return (
        "Continue the same Processing task. The runtime executed the exact final_script from your last "
        "JSON, but it was not confirmed as a successful readable candidate. Do not re-plan, broaden the "
        "task, or change anything unrelated to the factual blockers below.\n\n"
        f"Validation reason: {validation.get('reason')}\n"
        f"Latest candidate_id: {latest.get('candidate_id') or ''}\n"
        f"Latest factual blockers: {json.dumps(latest.get('factual_blockers') or [], ensure_ascii=False)}\n"
        f"Allowed revision cells: {json.dumps(latest.get('allowed_revision_cells') or [], ensure_ascii=False)}\n"
        f"Model-declared preserve violations: {json.dumps(declared_preserve_violations, ensure_ascii=False, default=str)}\n"
        f"Declared effect versus actual diff: {json.dumps(declared_effect_observation, ensure_ascii=False, default=str)}\n"
        f"Model/profile write-scope reconciliation: {json.dumps(write_scope_reconciliation, ensure_ascii=False, default=str)}\n"
        f"Adopted source formula-error obligations: {json.dumps(formula_error_obligations, ensure_ascii=False, default=str)}\n"
        f"Unresolved formula frontiers: {json.dumps(unresolved_formula_frontiers, ensure_ascii=False, default=str)}\n"
        f"Latest bounded artifact facts: {json.dumps(artifact_feedback, ensure_ascii=False, default=str)}\n"
        f"Latest stderr tail: {json.dumps((latest.get('execution') or {}).get('stderr_tail') or '', ensure_ascii=False)}\n"
        f"Remaining candidate executions: {session.remaining_executions}\n\n"
        "When Allowed revision cells is non-empty, change only those cells; referenced operands "
        "explain the failure but are not write targets. A declared-effect mismatch is only a factual "
        "difference between your own task_contract and the executed artifact, not a runtime judgment "
        "of task meaning. Use the local before/after facts and, when necessary, inspect the nearby "
        "range; then correct either the script or an inaccurate declaration. Your first declaration is "
        "provisional and may be revised when the observed diff proves it incomplete, but do not broaden it "
        "merely to silence a warning or fit accidental edits. A profile search hint is satisfied by an overlapping write "
        "target or an explicit evidence-backed no_change/unresolved decision; it never requires filling "
        "the whole hinted range. "
        f"{lineage_instruction} Then return one complete fenced JSON payload. "
        "After a successful probe, keep final_script byte-for-byte identical to that probed script."
    )


def _atomically_select_best_observed_candidate(
    payload: SDKProcessingPayload,
    session: CandidateProbeSession,
    artifacts: SDKProcessingArtifacts,
) -> SDKProcessingPayload:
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
    payload.final_script = script
    selected_validation = _attach_candidate_probe_validation(payload, session)
    artifacts.transcript.append(
        {
            "role": "runtime",
            "text": "atomically selected the best candidate supported by objective execution facts",
            "selected_candidate_id": candidate_id,
            "selection_reason": selection_reason,
            "rejected_script_sha256": rejected_sha256,
            "selected_script_sha256": selected_validation.get("script_sha256"),
        }
    )
    return payload


def _scope_review_surfaced_after_declaration_repair(
    previous: dict[str, Any],
    current: dict[str, Any],
    origin_blockers: list[str],
) -> bool:
    """Continue only when a declaration repair reveals a new review state.

    This is deliberately narrower than retrying every unverified candidate:
    the extra closure exists only when the model first declared cells preserved,
    then widened its declaration over those same observed writes. The already
    executed artifact remains the incumbent, and no extra turn is added to
    verified or ordinary scope-review paths.
    """

    return bool(
        previous.get("reason")
        in {
            "exact_final_script_needs_write_scope_reconciliation",
            "exact_final_script_contradicts_declared_effect",
        }
        and current.get("reason")
        == "exact_final_script_pending_scope_divergence_review"
        and current.get("artifact_usable")
        and current.get("matched_candidate_id")
        and any(
            str(item).startswith("declared_preserve_violation:")
            for item in origin_blockers
        )
    )


async def _confirm_probed_final_script(
    *,
    client: ClaudeSDKClient,
    payload: SDKProcessingPayload,
    artifacts: SDKProcessingArtifacts,
    session: CandidateProbeSession | None,
    prompt_payload: dict[str, Any],
    graph_session: OperationGraphSession,
) -> SDKProcessingPayload:
    if session is not None:
        session.configure_task_contract(payload.task_contract)
    validation = _attach_candidate_probe_validation(payload, session)
    if (
        session is not None
        and not session.executions
        and session.remaining_executions > 0
        and payload.final_script.strip()
    ):
        observation = session.execute(payload.final_script)
        artifacts.transcript.append(
            {
                "role": "runtime",
                "text": "automatically executed exact final script as first candidate",
                "candidate_id": observation.get("candidate_id"),
                "execution_verified": observation.get("execution_verified"),
                "factual_blockers": observation.get("factual_blockers") or [],
            }
        )
        validation = _attach_candidate_probe_validation(payload, session)

    if session is None or not payload.final_script.strip():
        return payload
    if validation.get("execution_verified"):
        return payload
    latest = session.executions[-1] if session.executions else {}
    if latest.get("execution_verified"):
        return _atomically_select_best_observed_candidate(payload, session, artifacts)
    if session.remaining_executions <= 0:
        return _atomically_select_best_observed_candidate(payload, session, artifacts)

    artifacts.transcript.append(
        {
            "role": "runtime",
            "text": (
                "requesting one same-session repair for a factual execution, artifact, "
                "or declared-effect contradiction"
            ),
            "candidate_probe_validation": validation,
        }
    )
    confirmed_payload = payload
    prior_validation = validation
    review_origin_blockers = [
        str(item)
        for item in (
            (session.executions[-1] if session.executions else {}).get(
                "factual_blockers"
            )
            or []
        )
    ]
    for review_round in range(2):
        confirmation_text, confirmation_result = await _query_and_drain_with_provider_retry(
            client,
            _candidate_probe_confirmation_prompt(prior_validation, session),
            artifacts,
        )
        _merge_result_usage(artifacts, confirmation_result)
        _raise_if_transient_provider_text(confirmation_text)
        confirmed, parse_report = _try_parse_payload_with_report(confirmation_text)
        parse_report["stage"] = (
            "same_session_candidate_factual_repair"
            if review_round == 0
            else "same_session_candidate_scope_review_closure"
        )
        artifacts.payload_parse_reports.append(parse_report)
        artifacts.transcript.append(
            {
                "role": "runtime",
                "text": (
                    "payload parse completed for same-session candidate confirmation"
                    if review_round == 0
                    else "payload parse completed for surfaced scope-review closure"
                ),
                "payload_parse_report": parse_report,
            }
        )
        if confirmed is None:
            break
        artifacts.final_text = confirmation_text
        confirmed = _attach_validated_operation_graph(
            confirmed,
            prompt_payload=prompt_payload,
            parse_report=parse_report,
            graph_session=graph_session,
        )
        session.configure_task_contract(confirmed.task_contract)
        confirmed_validation = _attach_candidate_probe_validation(confirmed, session)
        if (
            not confirmed_validation.get("matched_candidate_id")
            and session.remaining_executions > 0
            and confirmed.final_script.strip()
        ):
            latest = session.executions[-1] if session.executions else {}
            blockers = list(latest.get("factual_blockers") or [])
            observation = session.execute(
                confirmed.final_script,
                base_candidate_id=(str(latest.get("candidate_id") or "") or None),
                revision_reason=(
                    "Automatic final verification after factual blockers: "
                    + (
                        ", ".join(str(item) for item in blockers)
                        or "prior candidate was not verified"
                    )
                    if latest
                    else ""
                ),
            )
            artifacts.transcript.append(
                {
                    "role": "runtime",
                    "text": "automatically executed exact revised final script",
                    "candidate_id": observation.get("candidate_id"),
                    "execution_verified": observation.get("execution_verified"),
                    "factual_blockers": observation.get("factual_blockers") or [],
                }
            )
        confirmed_validation = _attach_candidate_probe_validation(confirmed, session)
        confirmed_payload = confirmed
        if confirmed_validation.get("execution_verified"):
            break
        if not _scope_review_surfaced_after_declaration_repair(
            prior_validation,
            confirmed_validation,
            review_origin_blockers,
        ):
            break
        artifacts.transcript.append(
            {
                "role": "runtime",
                "text": (
                    "declaration reconciliation exposed a still-pending scope review; "
                    "retaining the incumbent and requesting one evidence-closure turn"
                ),
                "candidate_probe_validation": confirmed_validation,
            }
        )
        session.require_grounded_scope_confirmation = True
        prior_validation = confirmed_validation
    return _atomically_select_best_observed_candidate(
        confirmed_payload,
        session,
        artifacts,
    )


_EXPLICIT_PREPASS_SYSTEMS = {
    "tabular_optimizer": TABULAR_OPTIMIZER_SYSTEM,
    "csv_rule_binder": CSV_RULE_BINDER_SYSTEM,
    "csv_schema_projector": CSV_SCHEMA_PROJECTOR_SYSTEM,
    "csv_numeric_order_reviewer": CSV_NUMERIC_ORDER_REVIEWER_SYSTEM,
    "workbook_editor": WORKBOOK_EDITOR_SYSTEM,
}


def _required_explicit_prepass_agents(prompt_payload: dict[str, Any]) -> list[str]:
    replay = prompt_payload.get("experience_replay") if isinstance(prompt_payload, dict) else {}
    control = replay.get("sdk_control_plan") if isinstance(replay, dict) else {}
    required = control.get("required_subagents") if isinstance(control, dict) else []
    names = [str(name) for name in required or [] if str(name) in _EXPLICIT_PREPASS_SYSTEMS]
    tabular_ir = prompt_payload.get("tabular_ir") if isinstance(prompt_payload, dict) else {}
    nodes = tabular_ir.get("nodes") if isinstance(tabular_ir, dict) else []
    if nodes:
        names.insert(0, "tabular_optimizer")
    return list(dict.fromkeys(names))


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


async def _drain(client: ClaudeSDKClient, artifacts: SDKProcessingArtifacts) -> tuple[str, ResultMessage | None]:
    last_text = ""
    result: ResultMessage | None = None
    async for message in client.receive_response():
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
    return last_text, result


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
        try:
            if timeout_sec:
                last_text, last_result = await asyncio.wait_for(
                    _query_and_drain_once(client, prompt, artifacts),
                    timeout=timeout_sec,
                )
            else:
                last_text, last_result = await _query_and_drain_once(client, prompt, artifacts)
        except asyncio.TimeoutError as exc:
            last_error = RuntimeError(f"provider query timed out after {timeout_sec:g} seconds")
            artifacts.transcript.append(
                {
                    "role": "runtime",
                    "text": str(last_error),
                    "provider_attempt": attempt_index + 1,
                    "provider_retries": retries,
                    "retryable": attempt_index < retries,
                    "runtime_budget": _provider_runtime_budget_snapshot(
                        prompt=prompt,
                        timeout_sec=timeout_sec,
                        retries=retries,
                        retry_delay_sec=base_delay,
                    ),
                }
            )
            if attempt_index >= retries:
                raise last_error from exc
            if base_delay:
                await asyncio.sleep(base_delay * (attempt_index + 1))
            continue
        except Exception as exc:
            last_error = exc
            retryable = _is_transient_provider_exception(exc) and attempt_index < retries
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
        if not _is_transient_provider_text(last_text) or attempt_index >= retries:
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


async def _query_and_drain_once(
    client: ClaudeSDKClient,
    prompt: str,
    artifacts: SDKProcessingArtifacts,
) -> tuple[str, ResultMessage | None]:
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
    **kwargs: Any,  # Accept but ignore extra kwargs (e.g., effort from Best-of-N diversity)
) -> tuple[SDKProcessingPayload, SDKProcessingArtifacts]:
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
    if cfg.candidate_probe_enabled and cfg.candidate_probe_max_executions > 0:
        workspace_path = Path(workspace_root).resolve()
        candidate_probe_session = CandidateProbeSession(
            workspace_root=workspace_path,
            probe_root=_candidate_probe_root(workspace_path),
            max_executions=cfg.candidate_probe_max_executions,
            timeout_sec=min(
                max(1, cfg.candidate_probe_timeout_sec),
                max(1, cfg.execution_timeout_sec),
            ),
            public_task=task_objective,
        )
        candidate_probe_session.configure_harness_write_hints(
            _collect_harness_write_hints(data_profiling)
        )
    options = _build_options(
        workspace_root=workspace_root,
        cfg=cfg,
        env=env,
        settings=settings,
        setting_sources=setting_sources,
        operation_graph_session=graph_session,
        candidate_probe_session=candidate_probe_session,
    )
    async with ClaudeSDKClient(options=options) as client:
        last_text, result = await _query_and_drain_with_provider_retry(client, prompt, artifacts)
        artifacts.final_text = last_text
        _merge_result_usage(artifacts, result)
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
        if _should_use_python_only_format_repair(parse_report, last_text):
            repair_prompt = _build_python_only_format_repair_prompt(parse_report)
        else:
            repair_prompt = _build_runtime_repair_prompt(repair_context)
        logger.info("sdk_processing first parse failed; issuing repair prompt")
        repair_text, repair_result = await _query_and_drain_with_provider_retry(client, repair_prompt, artifacts)
        if repair_text:
            artifacts.final_text = repair_text
        _merge_result_usage(artifacts, repair_result)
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

        if _should_use_python_only_format_repair(parse_report, artifacts.final_text):
            logger.info("sdk_processing format repair still lacked code; issuing strict python-only protocol repair")
            strict_repair_prompt = _build_python_only_format_repair_prompt(parse_report, strict_retry=True)
            strict_text, strict_result = await _query_and_drain_with_provider_retry(client, strict_repair_prompt, artifacts)
            if strict_text:
                artifacts.final_text = strict_text
            _merge_result_usage(artifacts, strict_result)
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
    _record_candidate_probe_usage(artifacts, candidate_probe_session)
    return SDKProcessingPayload(summary=artifacts.final_text[:2000]), artifacts
