from __future__ import annotations

from typing import Any, Dict, List

from tableflows.extraction.sqlbot_core.examples import FALLBACK_EXAMPLES
from tableflows.extraction.sqlbot_core.state import InternalAgentState


def build_retrieval_context(state: InternalAgentState) -> Dict[str, Any]:
    schema_context = state.get("schema_context", {}) or {}
    analysis_plan = state.get("analysis_plan", {}) or {}
    question = state["question"]
    q_lower = question.lower()
    routing = state.get("routing_decision", {}) or {}

    pattern_hints: List[str] = []
    if analysis_plan.get("requires_distinct") or "distinct" in q_lower or "unique" in q_lower:
        pattern_hints.append("Use SELECT DISTINCT for de-duplicated value retrieval.")
    if analysis_plan.get("requires_ordering") or "sorted" in q_lower or "alphabetical" in q_lower or "alphabetically" in q_lower:
        pattern_hints.append("Use ORDER BY with explicit ASC/DESC.")
    if analysis_plan.get("requested_limit") is not None:
        pattern_hints.append(f"Question requests a limited result set; enforce LIMIT {analysis_plan['requested_limit']}.")
    if "count" in q_lower:
        pattern_hints.append("Use COUNT(*) for total row counts.")
    if analysis_plan.get("requires_aggregation") or any(keyword in q_lower for keyword in ["average", "avg", "sum", "total", "统计"]):
        pattern_hints.append("Prefer explicit aggregation aliases in English.")
    if analysis_plan.get("mentioned_columns"):
        pattern_hints.append(
            "Prioritize these columns when planning SQL: "
            + ", ".join(analysis_plan.get("mentioned_columns", []))
        )

    examples: List[Dict[str, Any]] = []
    if routing.get("path") in {"standard", "full"}:
        for example in FALLBACK_EXAMPLES:
            pattern = example.get("pattern", "")
            if pattern == "join" and "join" in q_lower:
                examples.append(example)
            elif pattern == "distinct" and ("distinct" in q_lower or "unique" in q_lower):
                examples.append(example)
            elif pattern == "count" and "count" in q_lower:
                examples.append(example)
        if not examples:
            examples = FALLBACK_EXAMPLES[:2]

    return {
        "join_hints": schema_context.get("join_hints", []),
        "pattern_hints": pattern_hints,
        "similar_examples": examples,
    }
