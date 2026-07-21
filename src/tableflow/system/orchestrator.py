"""The DataFlow router agent.

A thin Claude SDK agent that decides which stages to run and calls them as
coarse-grained MCP tools. It holds NO sub-agents of its own — each stage tool
internally runs that module's full pipeline (which may use its own sub-agents).
This sidesteps the SDK constraint that sub-agents cannot nest.

claude_agent_sdk is imported lazily so the rest of the package imports without it.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from tableflow.core.config import (
    claude_sdk_env,
    claude_setting_sources,
    find_claude_settings_path,
    get_model,
)

from .prompts import build_router_system
from .registry import StageRegistry
from .stage_tools import build_stage_server

logger = logging.getLogger(__name__)


@dataclass
class RouterArtifacts:
    final_text: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    usage: dict[str, Any] = field(default_factory=dict)
    num_turns: int = 0
    cost_usd: float = 0.0
    error: str = ""


def _load_sdk():
    try:
        from claude_agent_sdk import ClaudeAgentOptions, query
    except ImportError as exc:  # pragma: no cover - env dependent
        raise RuntimeError(
            "DataFlow router requires claude-agent-sdk. Install it before running."
        ) from exc
    return ClaudeAgentOptions, query


def _allowed_tools(registry: StageRegistry) -> list[str]:
    return [f"mcp__dataflow__run_{spec.name}" for spec in registry.all()]


# The router is allowed to use Bash for simple tasks it can handle directly
# (e.g. "show first 5 rows", "deduplicate"). For complex work it should still
# route to the purpose-built stages.
_DISALLOWED_TOOLS = ["WebFetch", "WebSearch", "NotebookEdit"]


def _build_user_prompt(task: str, inputs: dict[str, Any]) -> str:
    import json

    return (
        f"User task:\n{task}\n\n"
        f"Provided inputs (JSON):\n{json.dumps(inputs, ensure_ascii=False, default=str)}\n\n"
        "Decide which stages to run and call them. When done, summarize the result."
    )


async def run_router(
    task: str,
    inputs: dict[str, Any],
    registry: StageRegistry,
    context: dict[str, Any],
    *,
    model_name: str = "",
    permission_mode: str = "bypassPermissions",
    max_turns: int = 20,
    deep_thinking: bool = False,
) -> dict[str, Any]:
    """Drive the router agent over one task. Returns a result dict.

    context is the run-scoped shared store; stage products and full results
    accumulate in it (context["results"][stage]).

    When deep_thinking is True, the router is forced to route to stages instead
    of handling simple tasks directly with Bash.
    """
    ClaudeAgentOptions, query = _load_sdk()

    # The web app normally points Claude SDK at the bundled localhost
    # Anthropic-to-OpenAI bridge. Start it lazily so users only need to launch
    # the backend and frontend, rather than managing a third process.
    try:
        from tableflow.core.openai_anthropic_proxy import ensure_local_proxy_running

        if ensure_local_proxy_running():
            logger.info("started local OpenAI-compatible Claude proxy")
    except Exception as exc:
        logger.warning("local Claude proxy startup failed: %s", exc)

    # Stash the caller's raw inputs so stage runners can fall back to them
    # (e.g. infer datasource_specs from input_paths) when the router's
    # inputs_json omits a path list it doesn't know how to build.
    context.setdefault("global_inputs", dict(inputs or {}))

    server = build_stage_server(registry, context)

    # In deep_thinking mode, disallow Bash/Read/Write/Edit so the router must
    # route to stages. In normal mode, allow them for simple direct handling.
    if deep_thinking:
        allowed = _allowed_tools(registry)
        disallowed = _DISALLOWED_TOOLS + ["Bash", "Read", "Write", "Edit"]
    else:
        allowed = _allowed_tools(registry) + ["Bash", "Read", "Write", "Edit"]
        disallowed = _DISALLOWED_TOOLS

    option_kwargs = {
        "system_prompt": build_router_system(registry, deep_thinking=deep_thinking),
        "model": model_name or get_model(),
        "mcp_servers": {"dataflow": server},
        "allowed_tools": allowed,
        "disallowed_tools": disallowed,
        "permission_mode": permission_mode,
        "max_turns": max_turns,
        "env": claude_sdk_env(),
        "setting_sources": claude_setting_sources("ROUTER"),
    }
    settings_path = find_claude_settings_path("ROUTER")
    if settings_path:
        option_kwargs["settings"] = settings_path
    options = ClaudeAgentOptions(**option_kwargs)

    artifacts = RouterArtifacts()
    prompt = _build_user_prompt(task, inputs)

    try:
        async for message in query(prompt=prompt, options=options):
            _capture(message, artifacts)
    except Exception as exc:  # pragma: no cover - runtime/SDK dependent
        captured_error = artifacts.final_text.strip()
        raw_error = str(exc)
        if not artifacts.error or artifacts.error == "Claude Code returned an error result: success":
            if captured_error.lower().startswith("api error:"):
                artifacts.error = captured_error
            elif raw_error != "Claude Code returned an error result: success":
                artifacts.error = raw_error
        logger.warning("router run failed: %s", artifacts.error)

    return {
        "task": task,
        "final_text": artifacts.final_text,
        "stage_results": context.get("results", {}),
        "products": {
            k: context[k]
            for k in (
                "extracted_csv",
                "processed_folder",
                "visualization_chart",
                "visualization_spec",
                "visualization_source",
            )
            if k in context
        },
        "tool_calls": artifacts.tool_calls,
        "usage": artifacts.usage,
        "num_turns": artifacts.num_turns,
        "cost_usd": artifacts.cost_usd,
        "error": artifacts.error,
    }


def _capture(message: Any, artifacts: RouterArtifacts) -> None:
    """Pull text, tool calls, and usage out of a streamed SDK message."""
    result_error = _sdk_result_error(message)
    if result_error:
        artifacts.error = result_error

    content = getattr(message, "content", None)
    if isinstance(content, list):
        for block in content:
            text = getattr(block, "text", None)
            if isinstance(text, str) and text.strip():
                artifacts.final_text = text
            name = getattr(block, "name", None)
            if name:
                artifacts.tool_calls.append(
                    {"name": name, "input": getattr(block, "input", None)}
                )

    usage = getattr(message, "usage", None)
    if isinstance(usage, dict) and usage:
        artifacts.usage = usage
    for attr in ("total_cost_usd", "num_turns"):
        value = getattr(message, attr, None)
        if value is not None:
            if attr == "total_cost_usd":
                artifacts.cost_usd = float(value)
            else:
                artifacts.num_turns = int(value)


def _sdk_result_error(message: Any) -> str:
    if not bool(getattr(message, "is_error", False)):
        return ""
    errors = [str(item) for item in (getattr(message, "errors", None) or []) if item]
    result_text = getattr(message, "result", None)
    message_error = getattr(message, "error", None)
    subtype = getattr(message, "subtype", None)
    api_status = getattr(message, "api_error_status", None)
    details = []
    if isinstance(result_text, str) and result_text.strip():
        details.append(result_text.strip())
    if message_error:
        details.append(f"error={message_error}")
    details.extend(errors)
    if api_status:
        details.append(f"api_error_status={api_status}")
    if subtype and subtype != "success":
        details.append(f"subtype={subtype}")
    if not details:
        details.append("is_error=true but Claude Code returned no error details")
        if subtype:
            details.append(f"subtype={subtype}")
    return f"Claude Code returned an error result: {'; '.join(details)}"
