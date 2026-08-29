"""LLM planning for conversation-triggered visualization.

The model does not draw pixels directly. It chooses a chart plan from the
available table preview, then the deterministic renderer creates the PNG/JSON
artifact. This keeps conversational visualization flexible while preserving
reproducible chart files.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from tableflow.core.config import (
    claude_sdk_env,
    claude_setting_sources,
    find_claude_settings_path,
)

from .advanced import SUPPORTED_ADVANCED_CHART_TYPES

logger = logging.getLogger(__name__)


SYSTEM_PROMPT = """You are a data visualization designer for tabular data.

Your job is to convert a user's conversational visualization request into one
safe chart plan. Do not write analysis reports. Do not invent columns. Use only
columns present in the preview. Prefer polished, readable charts over raw
defaults. If the user asks for "complex", "beautiful", "dashboard", "overview",
or "展示/看板/好看点/复杂点", prefer output_mode="dashboard" or a richer chart
such as horizontal_bar, area, donut, box, or heatmap when the data supports it.
For bar, horizontal_bar, pie, and donut, set x to a categorical column and y to
a numeric measure. For line and area, set x to a temporal column and y to a
numeric measure. For scatter and bubble, set both x and y to numeric columns.

Return STRICT JSON only, with this schema:
{
  "needs_confirmation": false,
  "message": "",
  "output_mode": "single_chart|dashboard",
  "chart_type": "bar|horizontal_bar|line|area|scatter|bubble|histogram|box|pie|donut|heatmap|dashboard",
  "x": "column name or null",
  "y": "column name or null",
  "color": "column name or null",
  "title": "short chart title",
  "limit": 20,
  "style": {
    "theme": "business|presentation|minimal",
    "label_mode": "auto|outside|inside",
    "palette": "business"
  },
  "transform": [
    {"type": "groupby|sort|limit|timeUnit", "field": "column name", "op": "sum|mean|count", "n": 20}
  ],
  "reason": "why this chart fits the request"
}

If the request is ambiguous or cannot be mapped safely, return:
{
  "needs_confirmation": true,
  "message": "short question for the user",
  "output_mode": "single_chart",
  "chart_type": null,
  "x": null,
  "y": null,
  "color": null,
  "title": "",
  "limit": 20,
  "style": {},
  "transform": [],
  "reason": "what is missing"
}
"""


async def plan_chart_with_llm(
    task: str,
    preview: dict[str, Any],
    recommendations: list[dict[str, Any]],
    *,
    model_name: str,
) -> dict[str, Any] | None:
    """Ask the model for one chart plan.

    Returns None if the SDK/model call fails, allowing the caller to fall back
    to deterministic rule-based planning.
    """
    if not task.strip():
        return None
    try:
        from claude_agent_sdk import ClaudeAgentOptions, query
    except ImportError:  # pragma: no cover - optional runtime dependency
        logger.info("claude-agent-sdk unavailable; falling back to rule visualization")
        return None

    prompt = _build_prompt(task, preview, recommendations)
    option_kwargs = dict(
        system_prompt=SYSTEM_PROMPT,
        model=model_name,
        tools=[],
        skills=[],
        allowed_tools=[],
        disallowed_tools=["Bash", "Read", "Write", "Edit", "WebFetch", "WebSearch"],
        max_turns=1,
        env=claude_sdk_env(),
        setting_sources=claude_setting_sources("VISUALIZATION"),
    )
    settings_path = find_claude_settings_path("VISUALIZATION")
    if settings_path:
        option_kwargs["settings"] = settings_path
    options = ClaudeAgentOptions(**option_kwargs)

    text_parts: list[str] = []
    try:
        async for message in query(prompt=prompt, options=options):
            content = getattr(message, "content", None)
            if isinstance(content, list):
                for block in content:
                    text = getattr(block, "text", None)
                    if isinstance(text, str):
                        text_parts.append(text)
    except Exception as exc:  # pragma: no cover - provider/runtime dependent
        logger.info("LLM chart planner failed; falling back to rules: %s", exc)
        return None

    plan = _parse_json("\n".join(text_parts))
    if not isinstance(plan, dict):
        return None
    return _normalize_plan(plan, preview)


def _build_prompt(
    task: str,
    preview: dict[str, Any],
    recommendations: list[dict[str, Any]],
) -> str:
    compact_preview = {
        "name": preview.get("name"),
        "rows": preview.get("rows"),
        "column_count": preview.get("column_count"),
        "columns": (preview.get("columns") or [])[:30],
        "head": (preview.get("head") or [])[:5],
    }
    return (
        f"User visualization request:\n{task}\n\n"
        "Table preview JSON:\n"
        f"{json.dumps(compact_preview, ensure_ascii=False, default=str)}\n\n"
        "Fast rule-based candidate chart configs:\n"
        f"{json.dumps(recommendations[:6], ensure_ascii=False, default=str)}\n\n"
        "Choose the best chart plan for the user's request. Use output_mode=dashboard "
        "for broad requests like 'make it more complex/beautiful' when a safe default "
        "exists. If the user did not provide enough detail and no safe default exists, "
        "set needs_confirmation=true."
    )


def _parse_json(text: str) -> Any:
    stripped = text.strip()
    if not stripped:
        return None
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        pass
    match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", stripped, re.S)
    if match:
        try:
            return json.loads(match.group(1))
        except json.JSONDecodeError:
            return None
    start = stripped.find("{")
    end = stripped.rfind("}")
    if start >= 0 and end > start:
        try:
            return json.loads(stripped[start:end + 1])
        except json.JSONDecodeError:
            return None
    return None


def _normalize_plan(plan: dict[str, Any], preview: dict[str, Any]) -> dict[str, Any]:
    columns = {str(c.get("name")) for c in (preview.get("columns") or []) if c.get("name")}
    chart_type = plan.get("chart_type")
    if chart_type is not None:
        chart_type = str(chart_type).strip().lower()
    aliases = {
        "column": "bar",
        "column_chart": "bar",
        "ranked_bar": "horizontal_bar",
        "hbar": "horizontal_bar",
        "density": "histogram",
        "violin": "box",
        "corr": "heatmap",
        "correlation": "heatmap",
    }
    chart_type = aliases.get(chart_type, chart_type)
    output_mode = _output_mode(plan.get("output_mode"))
    if output_mode == "dashboard" and chart_type is None:
        chart_type = "dashboard"
    if chart_type not in SUPPORTED_ADVANCED_CHART_TYPES:
        chart_type = None

    def _col(name: Any) -> str | None:
        if name is None:
            return None
        text = str(name)
        return text if text in columns else None

    limit = plan.get("limit", 20)
    try:
        limit = max(1, min(int(limit), 100))
    except (TypeError, ValueError):
        limit = 20

    needs_confirmation = bool(plan.get("needs_confirmation")) or not chart_type
    return {
        "needs_confirmation": needs_confirmation,
        "message": str(plan.get("message") or ""),
        "output_mode": output_mode,
        "chart_type": chart_type,
        "x": _col(plan.get("x")),
        "y": _col(plan.get("y")),
        "color": _col(plan.get("color")),
        "title": str(plan.get("title") or ""),
        "limit": limit,
        "style": plan.get("style") if isinstance(plan.get("style"), dict) else {},
        "transform": plan.get("transform") if isinstance(plan.get("transform"), list) else [],
        "reason": str(plan.get("reason") or ""),
    }


def _output_mode(value: Any) -> str:
    text = str(value or "single_chart").strip().lower()
    return "dashboard" if text == "dashboard" else "single_chart"
