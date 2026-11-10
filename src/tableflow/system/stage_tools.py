"""Wrap registered stages as MCP tools for the router agent.

Each stage becomes one coarse-grained tool (run_<stage>). Tool results are
stored in a run-scoped context dict so downstream stages can reference upstream
products (e.g. extracted_csv, processed_folder) without the agent shuttling
large payloads through the prompt.

claude_agent_sdk is imported lazily so the registry/stages modules stay
importable without the SDK installed (for unit tests).
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from .registry import StageRegistry

logger = logging.getLogger(__name__)

# Wall-clock budget for a single stage invocation. Stages run full LLM agent
# sessions internally; without a cap a hung gateway call blocks the whole
# router run until the outer driver timeout (measured failure mode: task_206
# in the deep-thinking batch died this way).
_STAGE_TIMEOUT_SEC = 600.0

# Max invocations per stage per run. Repeated identical calls burn router
# turns on full-price LLM sessions (measured: task_215 called extraction 4x
# until the turn budget ran out). The router may still retry with CHANGED
# inputs up to this many times.
_MAX_STAGE_ATTEMPTS = 3


def _ok(payload: Any) -> dict[str, Any]:
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, default=str)
    return {"content": [{"type": "text", "text": text}]}


def _err(message: str, *, transient: bool = False, advice: str = "") -> dict[str, Any]:
    """Return a tool error with an explicit retry policy.

    transient=True marks infrastructure failures (gateway timeouts, connection
    resets) where an immediate retry is reasonable; permanent errors carry a
    concrete "switch path" suggestion instead, so the router stops ramming the
    same wall (measured: raw tracebacks made it retry the same failing stage
    until max_turns).
    """
    prefix = "TRANSIENT" if transient else "PERMANENT"
    text = f"ERROR [{prefix}]: {message}"
    if advice:
        text += f"\nSuggested action: {advice}"
    return {"content": [{"type": "text", "text": text}], "isError": True}


_TRANSIENT_MARKERS = (
    "timed out",
    "timeout",
    "connection",
    "connect",
    "connectionrefused",
    "connectionreset",
    "temporarily unavailable",
    "502",
    "503",
    "504",
    "rate limit",
    "overloaded",
)


def _classify_error(exc: Exception) -> bool:
    """Heuristic: infrastructure/gateway failures are transient."""
    text = f"{type(exc).__name__}: {exc}".lower()
    return any(marker in text for marker in _TRANSIENT_MARKERS)


def _summarize(stage_name: str, result: dict[str, Any]) -> dict[str, Any]:
    """Return a compact, agent-friendly summary instead of the full payload."""
    summary: dict[str, Any] = {"stage": stage_name, "success": bool(result.get("success", True))}
    if stage_name == "extraction":
        qrd = result.get("query_result_data") or {}
        summary["row_count"] = qrd.get("row_count")
        summary["columns"] = qrd.get("columns")
        summary["extracted_csv"] = result.get("extracted_csv")
        summary["extracted_artifact"] = result.get("extracted_artifact")
        summary["extraction_success"] = result.get("extraction_success")
        summary["publication"] = result.get("publication")
        summary["output_contract_validation"] = result.get("output_contract_validation")
        summary["delivery_validation"] = result.get("delivery_validation")
        summary["error"] = result.get("error")
        # Transparently surface the quality signals the stage already paid
        # for. Without these the router cannot tell a real result from a
        # NULL-padded fake and burns extra turns re-inspecting the CSV with
        # Bash (measured: this is part of why one stage call costs 5-8 turns).
        summary["preview"] = list(qrd.get("data") or [])[:3]
        summary["semantic_risk"] = {
            "level": result.get("semantic_risk_level"),
            "score": result.get("semantic_risk_score"),
            "signals": (result.get("semantic_risk_signals") or [])[:6],
        }
        summary["selected_phase"] = (result.get("hybrid_metrics") or {}).get("selected_phase")
        # Boundary verdict from the typed artifact registry (schema +
        # provenance + deterministic checks at publish time). This is the
        # handoff contract the router sees before building on the product.
        _artifact = result.get("artifact") or {}
        if _artifact:
            summary["boundary_verification"] = {
                "status": (_artifact.get("verification") or {}).get("status"),
                "issues": (_artifact.get("verification") or {}).get("issues"),
                "provenance": {
                    "sources": [
                        s.get("source")
                        for s in ((_artifact.get("provenance") or {}).get("datasource_specs") or [])
                        if s.get("source")
                    ][:4],
                    "sql": ((_artifact.get("provenance") or {}).get("sql") or "")[:200],
                },
            }
        if result.get("boundary_issues"):
            summary["boundary_issues"] = result["boundary_issues"]
        # Next-step signpost: an extracted table is raw material, not the
        # deliverable. Without this hint the router treats success=True as a
        # finish line (measured: 17/22 extraction calls were followed by the
        # router doing head/wc then wrapping up instead of handing real
        # computation work to run_processing).
        summary["next_step_hint"] = (
            "This table is raw material, not automatically the deliverable. If it "
            "still needs computing/aggregating/reformatting, hand it to "
            "run_processing; if the user needs interpretation or conclusions, "
            "hand it to run_analysis with the original question; if it IS the "
            "final answer, deliver it."
        )
        summary["error_type"] = result.get("error_type")
        summary["error_type"] = result.get("error_type")

    elif stage_name == "processing":
        summary["processed_folder"] = result.get("processed_folder")
        summary["artifacts"] = result.get("selected_artifacts") or []
        if not result.get("success"):
            summary["error"] = (result.get("publication_error") or
                                (result.get("task_outcome") or {}).get("failure") or result.get("error"))
    elif stage_name == "analysis":
        summary["status"] = result.get("status", "completed")
        summary["response_type"] = result.get("response_type")
        summary["answer"] = result.get("answer")
        summary["summary"] = result.get("summary")
        summary["key_findings"] = [
            {
                "title": item.get("title"),
                "finding": item.get("finding"),
                "confidence": item.get("confidence"),
            }
            for item in (result.get("key_findings") or [])
            if isinstance(item, dict)
        ]
        summary["report_generated"] = (result.get("_meta") or {}).get("report_generated")
        if result.get("needs_input"):
            summary["needs_input"] = result.get("needs_input")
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


def _input_fingerprint(inputs: dict[str, Any]) -> str:
    """Stable fingerprint of stage inputs for idempotent reuse."""
    return json.dumps(inputs, ensure_ascii=False, sort_keys=True, default=str)


def build_stage_server(registry: StageRegistry, context: dict[str, Any]):
    """Create an MCP server exposing one tool per registered stage.

    context is the run-scoped shared store; it is mutated by stage runners and
    also accumulates each stage's full result under context["results"][name].
    """
    from claude_agent_sdk import create_sdk_mcp_server, tool

    context.setdefault("results", {})
    context.setdefault("stage_attempts", {})
    context.setdefault("stage_fingerprints", {})
    tools = []

    for spec in registry.all():
        # Bind spec via default arg to avoid late-binding in the closure.
        @tool(f"run_{spec.name}", spec.description, {"inputs_json": str})
        async def _stage_tool(args: dict[str, Any], _spec=spec) -> dict[str, Any]:
            name = _spec.name
            attempts = context["stage_attempts"]
            fingerprints: dict[str, str] = context["stage_fingerprints"]

            raw = args.get("inputs_json") or "{}"
            try:
                inputs = json.loads(raw) if isinstance(raw, str) else dict(raw)
            except json.JSONDecodeError as exc:
                return _err(f"inputs_json is not valid JSON: {exc}")

            fingerprint = _input_fingerprint(inputs)
            prior_fp = fingerprints.get(name)
            attempt_no = int(attempts.get(name, 0)) + 1

            # Idempotent reuse: identical inputs return the cached result
            # instead of re-running a full LLM session. Identical retries
            # were measured to burn the whole turn budget (task_215: 4
            # extraction calls, ~110s each, same question).
            if attempt_no > 1 and prior_fp == fingerprint:
                cached = context["results"].get(name)
                if isinstance(cached, dict):
                    summary = _summarize(name, cached)
                    summary["reused"] = True
                    summary["message"] = (
                        "Inputs are identical to the previous call; returning the "
                        "cached result. To retry differently, change the inputs "
                        "(e.g. rephrase the question or adjust the datasource list)."
                    )
                    return _ok(summary)

            if attempt_no > _MAX_STAGE_ATTEMPTS:
                cached = context["results"].get(name)
                if isinstance(cached, dict):
                    summary = _summarize(name, cached)
                    summary["budget_exhausted"] = True
                    summary["message"] = (
                        f"{name} has been invoked {attempt_no - 1} times; the attempt "
                        "budget is exhausted. Use the latest result above, or solve "
                        "the remaining step yourself with Bash."
                    )
                    return _ok(summary)
                return _err(
                    f"{name} stage attempt budget ({_MAX_STAGE_ATTEMPTS}) exhausted",
                    transient=False,
                    advice="continue with Bash or answer from what you already have",
                )

            attempts[name] = attempt_no
            fingerprints[name] = fingerprint
            try:
                result = await asyncio.wait_for(
                    _spec.runner(inputs, context), timeout=_STAGE_TIMEOUT_SEC
                )
            except asyncio.TimeoutError:
                logger.warning("stage %s timed out after %ss", name, _STAGE_TIMEOUT_SEC)
                return _err(
                    f"{name} stage timed out after {_STAGE_TIMEOUT_SEC:.0f}s",
                    transient=True,
                    advice="retry once; if it times out again, fall back to Bash",
                )
            except Exception as exc:
                transient = _classify_error(exc)
                logger.info("stage %s failed (transient=%s): %s", name, transient, exc)
                advice = (
                    "retry the same call once — this looks like a gateway/network hiccup"
                    if transient
                    else "change your approach: rephrase the question, adjust inputs, or use Bash"
                )
                return _err(f"{name} stage failed: {exc}", transient=transient, advice=advice)
            context["results"][name] = result
            logger.info("stage %s done: success=%s", name, result.get("success", True))
            return _ok(_summarize(name, result))

        tools.append(_stage_tool)

    return create_sdk_mcp_server(name="dataflow", version="1.0.0", tools=tools)
