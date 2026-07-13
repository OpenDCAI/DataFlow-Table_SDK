"""Drive a ClaudeSDKClient through the 6-stage orchestrator pipeline.

Responsibilities:
- Build options (system prompt, MCP server, sub-agents, allowed tools).
- Stream messages, capture transcript + usage + tool calls.
- Parse the final fenced JSON, falling back to a repair turn and finally to
  a permissive text fallback so callers always receive the documented schema.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient
from claude_agent_sdk.types import (
    AssistantMessage,
    ResultMessage,
    TextBlock,
    ToolUseBlock,
)

from tableflow.core.config import (
    claude_sdk_env,
    claude_setting_sources,
    find_claude_settings_path,
)

from ..config import RunConfig
from ..prompts.system_prompts import ORCHESTRATOR_SYSTEM, REPAIR_PROMPT
from ..tools.insight_tools import build_insight_mcp_server
from .subagents import build_subagents

logger = logging.getLogger(__name__)


REQUIRED_KEYS = {
    "synthesized_insights",
    "raw_insights",
    "summary",
    "detailed_appendix",
}

_FENCE_RE = re.compile(r"```json\s*(\{.*?\})\s*```", re.DOTALL)
_LOOSE_RE = re.compile(r"(\{[^{}]*?\"synthesized_insights\".*?\})", re.DOTALL)


def _empty_payload() -> Dict[str, Any]:
    return {
        "synthesized_insights": [],
        "raw_insights": [],
        "summary": "",
        "detailed_appendix": {
            "per_source": {},
            "image_findings": [],
            "cross_findings": [],
        },
    }


def _normalize_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    out = _empty_payload()
    for k in REQUIRED_KEYS:
        if k in payload:
            out[k] = payload[k]
    appendix = out.get("detailed_appendix") or {}
    if not isinstance(appendix, dict):
        appendix = {}
    appendix.setdefault("per_source", {})
    appendix.setdefault("image_findings", [])
    appendix.setdefault("cross_findings", [])
    out["detailed_appendix"] = appendix
    return out


def _try_parse(text: str) -> Optional[Dict[str, Any]]:
    if not text:
        return None
    for regex in (_FENCE_RE, _LOOSE_RE):
        for match in regex.finditer(text):
            chunk = match.group(1)
            try:
                payload = json.loads(chunk)
            except Exception:
                continue
            if isinstance(payload, dict) and REQUIRED_KEYS.issubset(payload.keys()):
                return _normalize_payload(payload)
    return None


@dataclass
class RunArtifacts:
    transcript: List[Dict[str, Any]] = field(default_factory=list)
    final_text: str = ""
    tool_calls: List[Dict[str, Any]] = field(default_factory=list)
    usage: Dict[str, Any] = field(default_factory=dict)
    cost_usd: float = 0.0
    duration_ms: int = 0
    num_turns: int = 0
    repaired: bool = False
    parse_error: Optional[str] = None


def _collect_text(message: AssistantMessage) -> str:
    parts: List[str] = []
    for block in message.content:
        if isinstance(block, TextBlock):
            parts.append(block.text)
    return "\n".join(parts)


async def _drain(
    client: ClaudeSDKClient, artifacts: RunArtifacts
) -> Tuple[str, Optional[ResultMessage]]:
    last_text = ""
    result: Optional[ResultMessage] = None
    async for message in client.receive_response():
        if isinstance(message, AssistantMessage):
            text = _collect_text(message)
            if text:
                last_text = text
                artifacts.transcript.append({"role": "assistant", "text": text})
            for block in message.content:
                if isinstance(block, ToolUseBlock):
                    artifacts.tool_calls.append(
                        {"name": block.name, "id": block.id}
                    )
        elif isinstance(message, ResultMessage):
            result = message
    return last_text, result


def _merge_result(artifacts: RunArtifacts, result: Optional[ResultMessage]) -> None:
    if result is None:
        return
    artifacts.duration_ms += int(getattr(result, "duration_ms", 0) or 0)
    artifacts.num_turns += int(getattr(result, "num_turns", 0) or 0)
    artifacts.cost_usd += float(getattr(result, "total_cost_usd", 0.0) or 0.0)
    usage = getattr(result, "usage", None) or {}
    for key, value in usage.items():
        if isinstance(value, (int, float)):
            artifacts.usage[key] = artifacts.usage.get(key, 0) + value


def _build_options(cfg: RunConfig) -> ClaudeAgentOptions:
    server = build_insight_mcp_server()
    agents = build_subagents(cfg)
    # Disable the CLI's non-essential traffic; those probes bypass
    # ANTHROPIC_BASE_URL and hit anthropic.com directly, causing 401s + hangs
    # against a custom endpoint/proxy.
    env = claude_sdk_env(cfg.extra_env)
    option_kwargs: dict[str, Any] = dict(
        system_prompt=ORCHESTRATOR_SYSTEM,
        model=cfg.model_name,
        fallback_model=cfg.fallback_model,
        mcp_servers={"insight": server},
        allowed_tools=list(cfg.allowed_tools),
        disallowed_tools=list(cfg.disallowed_tools),
        agents=agents,
        permission_mode=cfg.permission_mode,
        max_turns=cfg.max_turns,
        env=env,
        setting_sources=claude_setting_sources("ANALYSIS"),
    )
    settings_path = find_claude_settings_path("ANALYSIS")
    if settings_path:
        option_kwargs["settings"] = settings_path
    return ClaudeAgentOptions(**option_kwargs)


def _build_user_prompt(folder: str, meta: Dict[str, Any]) -> str:
    goal = (meta or {}).get("goal") or (meta or {}).get("question") or ""
    extra = ""
    if isinstance(meta, dict) and meta:
        try:
            extra = "\n\nMETA-INFO JSON:\n" + json.dumps(meta, ensure_ascii=False)
        except Exception:
            extra = ""
    goal_block = goal.strip() or "(no explicit goal supplied — infer from data)"
    return (
        f"Analyze the data folder: {folder}\n"
        f"Global analytical goal: {goal_block}\n"
        "Run the 6-stage pipeline. Use the insight MCP tools and the "
        "datasource / crossover sub-agents via the Task tool. End with the "
        "single fenced JSON block defined in the system prompt."
        f"{extra}"
    )


async def run_orchestrator(
    folder: str,
    meta: Dict[str, Any],
    cfg: RunConfig,
) -> Tuple[Dict[str, Any], RunArtifacts]:
    options = _build_options(cfg)
    artifacts = RunArtifacts()
    async with ClaudeSDKClient(options=options) as client:
        await client.query(_build_user_prompt(folder, meta))
        last_text, result = await _drain(client, artifacts)
        artifacts.final_text = last_text
        _merge_result(artifacts, result)

        payload = _try_parse(last_text)
        if payload is None:
            logger.info("first parse failed; sending REPAIR_PROMPT")
            artifacts.repaired = True
            await client.query(REPAIR_PROMPT)
            repair_text, repair_result = await _drain(client, artifacts)
            _merge_result(artifacts, repair_result)
            if repair_text:
                artifacts.final_text = repair_text
                payload = _try_parse(repair_text)

        if payload is None:
            artifacts.parse_error = "could not parse fenced JSON"
            payload = _empty_payload()
            payload["summary"] = (artifacts.final_text or "")[:1000]
            payload["detailed_appendix"]["unparsed_text"] = artifacts.final_text

    return payload, artifacts
