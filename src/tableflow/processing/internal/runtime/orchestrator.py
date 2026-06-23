from __future__ import annotations

import json
import logging
import re
import asyncio
import os
import copy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient
from claude_agent_sdk.types import AssistantMessage, ResultMessage, TextBlock, ToolUseBlock
from .agent_selection import (
    select_agent_definitions,
    select_disallowed_tools,
    select_orchestrator_system_prompt,
)

from .config import SDKProcessingConfig
from .experience_replay import build_experience_replay
from .models import SDKProcessingPayload
from .prompts import (
    CSV_RULE_BINDER_SYSTEM,
    CSV_NUMERIC_ORDER_REVIEWER_SYSTEM,
    CSV_SCHEMA_PROJECTOR_SYSTEM,
    ORCHESTRATOR_SYSTEM,
    PROCESSING_OUTPUT_SCHEMA,
    REPAIR_PROMPT_TEMPLATE,
    SHORT_CONTEXT_ORCHESTRATOR_SYSTEM,
    WORKBOOK_EDITOR_SYSTEM,
)
from .subagents import build_subagents
from .tools import build_processing_mcp_server

logger = logging.getLogger(__name__)
_PROJECT_ROOT = Path(__file__).resolve().parents[2]

_FENCE_RE = re.compile(r"```json\s*(\{.*?\})\s*```", re.DOTALL)
_LOOSE_RE = re.compile(r"(\{.*\"final_script\".*\})", re.DOTALL)
_TRANSIENT_PROVIDER_PATTERNS = (
    "API Error: 503",
    "No available accounts",
    "rate limit",
    "temporarily unavailable",
    "server-side issue",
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

    def merge(self, other: "SDKProcessingArtifacts") -> None:
        self.transcript.extend(other.transcript)
        self.tool_calls.extend(other.tool_calls)
        self.final_text = other.final_text or self.final_text
        self.total_cost_usd += float(other.total_cost_usd or 0.0)
        self.duration_ms += int(other.duration_ms or 0)
        self.num_turns += int(other.num_turns or 0)
        self.repaired = self.repaired or other.repaired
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
    if not text:
        return None
    for regex in (_FENCE_RE, _LOOSE_RE):
        for match in regex.finditer(text):
            try:
                payload = json.loads(match.group(1))
            except Exception:
                continue
            try:
                parsed = SDKProcessingPayload.model_validate(_normalize_payload_for_schema(payload))
            except Exception:
                continue
            if not str(parsed.final_script or "").strip():
                continue
            return parsed
    return None


def _is_transient_provider_text(text: str) -> bool:
    lowered = (text or "").lower()
    return any(pattern.lower() in lowered for pattern in _TRANSIENT_PROVIDER_PATTERNS)


def _raise_if_transient_provider_text(text: str) -> None:
    if _is_transient_provider_text(text):
        excerpt = (text or "").strip().replace("\n", " ")[:500]
        raise RuntimeError(f"transient provider error from Claude SDK backend: {excerpt}")


def _build_prompt_payload(
    *,
    task_objective: str,
    score_rule: str,
    workspace_manifest: list[dict[str, Any]],
    workbook_task_contract: dict[str, Any],
    data_profiling: dict[str, Any],
    repair_context: dict[str, Any] | None = None,
) -> str:
    payload: dict[str, Any] = {
        "task_objective": task_objective,
        "public_score_rule_text": score_rule or "",
        "workspace_manifest": workspace_manifest,
        "workbook_task_contract": workbook_task_contract,
        "data_profiling": data_profiling,
        "experience_replay": build_experience_replay(
            task_objective=task_objective,
            workspace_manifest=workspace_manifest,
            workbook_task_contract=workbook_task_contract,
            data_profiling=data_profiling,
        ),
    }
    if repair_context:
        payload["repair_context"] = repair_context
    return payload


def _format_prompt_payload(payload: dict[str, Any]) -> str:
    return (
        "Solve this DataFlow-Table processing task using the provided public workspace files and SDK tools.\n"
        "Build evidence first, then synthesize the final script.\n\n"
        + json.dumps(payload, ensure_ascii=False, indent=2, default=str)
    )


def _build_prompt(
    *,
    task_objective: str,
    score_rule: str,
    workspace_manifest: list[dict[str, Any]],
    workbook_task_contract: dict[str, Any],
    data_profiling: dict[str, Any],
    repair_context: dict[str, Any] | None = None,
) -> str:
    return _format_prompt_payload(
        _build_prompt_payload(
            task_objective=task_objective,
            score_rule=score_rule,
            workspace_manifest=workspace_manifest,
            workbook_task_contract=workbook_task_contract,
            data_profiling=data_profiling,
            repair_context=repair_context,
        )
    )


def _build_options(
    *,
    workspace_root: str | Path,
    cfg: SDKProcessingConfig,
    env: dict[str, str],
    settings: str | None,
    setting_sources: list[str] | None,
) -> ClaudeAgentOptions:
    extra_args: dict[str, str | None] = {}
    if cfg.bare_mode:
        extra_args["bare"] = None
    default_system_prompt = SHORT_CONTEXT_ORCHESTRATOR_SYSTEM if cfg.short_context_mode else ORCHESTRATOR_SYSTEM
    system_prompt = select_orchestrator_system_prompt(default_system_prompt)
    process_cwd = str(_PROJECT_ROOT.resolve())
    default_agents = {} if cfg.short_context_mode else build_subagents(cfg)
    agents = {} if cfg.short_context_mode else select_agent_definitions(cfg, default_agents)
    thinking, max_thinking_tokens = _thinking_options(cfg)
    return ClaudeAgentOptions(
        system_prompt=system_prompt,
        model=cfg.model_name,
        fallback_model=cfg.fallback_model,
        mcp_servers={"table_processing": build_processing_mcp_server(workspace_root)},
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
        setting_sources=setting_sources,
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
    settings: str | None,
    setting_sources: list[str] | None,
) -> ClaudeAgentOptions:
    extra_args: dict[str, str | None] = {}
    if cfg.bare_mode:
        extra_args["bare"] = None
    allowed_tools = [tool for tool in cfg.allowed_tools if tool != "Task"]
    process_cwd = str(_PROJECT_ROOT.resolve())
    thinking, max_thinking_tokens = _thinking_options(cfg)
    return ClaudeAgentOptions(
        system_prompt=system_prompt,
        model=cfg.model_name,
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
        setting_sources=setting_sources,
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


_EXPLICIT_PREPASS_SYSTEMS = {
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
    reports: list[dict[str, Any]] = []
    for name in _required_explicit_prepass_agents(prompt_payload):
        system_prompt = _EXPLICIT_PREPASS_SYSTEMS[name]
        options = _build_prepass_options(
            workspace_root=workspace_root,
            cfg=cfg,
            env=env,
            system_prompt=system_prompt,
            settings=settings,
            setting_sources=setting_sources,
        )
        sub_artifacts = SDKProcessingArtifacts()
        sub_prompt = (
            "Run your specialist pass on this public DataFlow-Table task. "
            "Return only your specialist JSON report; do not write final code.\n\n"
            + json.dumps(prompt_payload, ensure_ascii=False, indent=2, default=str)
        )
        async with ClaudeSDKClient(options=options) as client:
            text, result = await _query_and_drain_with_provider_retry(client, sub_prompt, sub_artifacts)
            sub_artifacts.final_text = text
            _merge_result_usage(sub_artifacts, result)
        artifacts.merge(sub_artifacts)
        reports.append(
            {
                "agent": name,
                "text": text,
                "tool_call_count": len(sub_artifacts.tool_calls),
                "num_turns": sub_artifacts.num_turns,
                "usage": sub_artifacts.usage,
                "cost": sub_artifacts.total_cost_usd,
            }
        )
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
    for attempt_index in range(retries + 1):
        await client.query(prompt)
        last_text, last_result = await _drain(client, artifacts)
        if not _is_transient_provider_text(last_text) or attempt_index >= retries:
            return last_text, last_result
        artifacts.transcript.append(
            {
                "role": "runtime",
                "text": f"transient provider response; retrying query {attempt_index + 1}/{retries}",
            }
        )
        if base_delay:
            await asyncio.sleep(base_delay * (attempt_index + 1))
    return last_text, last_result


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
    repair_context: dict[str, Any] | None = None,
) -> tuple[SDKProcessingPayload, SDKProcessingArtifacts]:
    prompt_payload = _build_prompt_payload(
        task_objective=task_objective,
        score_rule=score_rule,
        workspace_manifest=workspace_manifest,
        workbook_task_contract=workbook_task_contract,
        data_profiling=data_profiling,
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
    options = _build_options(
        workspace_root=workspace_root,
        cfg=cfg,
        env=env,
        settings=settings,
        setting_sources=setting_sources,
    )
    async with ClaudeSDKClient(options=options) as client:
        last_text, result = await _query_and_drain_with_provider_retry(client, prompt, artifacts)
        artifacts.final_text = last_text
        _merge_result_usage(artifacts, result)
        _raise_if_transient_provider_text(last_text)
        parsed = _try_parse_payload(last_text)
        if parsed is not None:
            return parsed, artifacts

        artifacts.repaired = True
        repair_prompt = REPAIR_PROMPT_TEMPLATE.format(
            execution_error=json.dumps((repair_context or {}).get("execution_error", ""), ensure_ascii=False),
            public_feedback=json.dumps((repair_context or {}).get("public_feedback", {}), ensure_ascii=False, default=str),
            semantic_risk_review=json.dumps((repair_context or {}).get("semantic_risk_review", {}), ensure_ascii=False, default=str),
            previous_payload=json.dumps((repair_context or {}).get("previous_payload", {}), ensure_ascii=False, default=str),
            schema=PROCESSING_OUTPUT_SCHEMA,
        )
        logger.info("sdk_processing first parse failed; issuing repair prompt")
        repair_text, repair_result = await _query_and_drain_with_provider_retry(client, repair_prompt, artifacts)
        if repair_text:
            artifacts.final_text = repair_text
        _merge_result_usage(artifacts, repair_result)
        _raise_if_transient_provider_text(artifacts.final_text)
        parsed = _try_parse_payload(artifacts.final_text)
        if parsed is not None:
            return parsed, artifacts

    artifacts.parse_error = "could not parse orchestrator json payload"
    return SDKProcessingPayload(summary=artifacts.final_text[:2000]), artifacts
