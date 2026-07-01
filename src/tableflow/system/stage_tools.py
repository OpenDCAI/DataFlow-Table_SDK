"""Wrap registered stages as MCP tools for the router agent.

Each stage becomes one coarse-grained tool (run_<stage>). Tool results are
stored in a run-scoped context dict so downstream stages can reference upstream
products (e.g. extracted_csv, processed_folder) without the agent shuttling
large payloads through the prompt.

claude_agent_sdk is imported lazily so the registry/stages modules stay
importable without the SDK installed (for unit tests).
"""

from __future__ import annotations

import json
import logging
from typing import Any

from .registry import StageRegistry

logger = logging.getLogger(__name__)


def _ok(payload: Any) -> dict[str, Any]:
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, default=str)
    return {"content": [{"type": "text", "text": text}]}


def _err(message: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": f"ERROR: {message}"}], "isError": True}


def _summarize(stage_name: str, result: dict[str, Any]) -> dict[str, Any]:
    """Return a compact, agent-friendly summary instead of the full payload."""
    summary: dict[str, Any] = {"stage": stage_name, "success": bool(result.get("success", True))}
    if stage_name == "extraction":
        qrd = result.get("query_result_data") or {}
        summary["row_count"] = qrd.get("row_count")
        summary["columns"] = qrd.get("columns")
        summary["extracted_csv"] = result.get("extracted_csv")
        summary["error"] = result.get("error")
    elif stage_name == "processing":
        summary["run_dir"] = result.get("run_dir")
        summary["processed_folder"] = result.get("processed_folder")
        summary["selected_attempt"] = result.get("selected_attempt")
    elif stage_name == "analysis":
        summary["summary"] = result.get("summary")
        summary["synthesized_insights"] = result.get("synthesized_insights")
    elif stage_name == "visualization":
        preview = result.get("preview") or {}
        chart = result.get("chart") or {}
        llm_plan = result.get("llm_plan") or {}
        summary["source_path"] = result.get("source_path")
        summary["rows"] = preview.get("rows")
        summary["columns"] = [c.get("name") for c in (preview.get("columns") or [])]
        summary["recommendations"] = result.get("recommendations")
        summary["visualization_lane"] = result.get("visualization_lane")
        summary["visualization_mode"] = result.get("visualization_mode")
        summary["chart_type"] = chart.get("chart_type") or llm_plan.get("chart_type")
        summary["title"] = chart.get("title") or llm_plan.get("title")
        summary["planner_message"] = result.get("planner_message")
        summary["planner_reason"] = result.get("planner_reason")
        summary["image_path"] = result.get("image_path") or chart.get("image_path")
        summary["spec_path"] = result.get("spec_path") or chart.get("spec_path")
        summary["recommend_only"] = result.get("recommend_only")
    return summary


def build_stage_server(registry: StageRegistry, context: dict[str, Any]):
    """Create an MCP server exposing one tool per registered stage.

    context is the run-scoped shared store; it is mutated by stage runners and
    also accumulates each stage's full result under context["results"][name].
    """
    from claude_agent_sdk import create_sdk_mcp_server, tool

    context.setdefault("results", {})
    tools = []

    for spec in registry.all():
        # Bind spec via default arg to avoid late-binding in the closure.
        @tool(f"run_{spec.name}", spec.description, {"inputs_json": str})
        async def _stage_tool(args: dict[str, Any], _spec=spec) -> dict[str, Any]:
            raw = args.get("inputs_json") or "{}"
            try:
                inputs = json.loads(raw) if isinstance(raw, str) else dict(raw)
            except json.JSONDecodeError as exc:
                return _err(f"inputs_json is not valid JSON: {exc}")
            try:
                result = await _spec.runner(inputs, context)
            except Exception as exc:
                logger.info("stage %s failed: %s", _spec.name, exc)
                return _err(f"{_spec.name} stage failed: {exc}")
            context["results"][_spec.name] = result
            logger.info("stage %s done: success=%s", _spec.name, result.get("success", True))
            return _ok(_summarize(_spec.name, result))

        tools.append(_stage_tool)

    return create_sdk_mcp_server(name="dataflow", version="1.0.0", tools=tools)
