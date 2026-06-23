from __future__ import annotations

import re
from typing import Any, Dict, List

from tableflow.extraction.core.state import InternalAgentState


def analyze_question(state: InternalAgentState) -> Dict[str, Any]:
    question = state["question"]
    q_lower = question.lower()
    schema_context = state.get("schema_context", {}) or {}
    schema_text = schema_context.get("schema_text", "")

    plan: Dict[str, Any] = {
        "requires_distinct": any(word in q_lower for word in ("distinct", "unique")) or any(
            word in question for word in ("去重", "唯一")
        ),
        "requires_join": len(state.get("datasource_specs", [])) > 1 or "join" in q_lower or "关联" in question,
        "requires_ordering": any(
            word in q_lower
            for word in ("sort", "sorted", "order", "ascending", "descending", "alphabetical", "top")
        ) or any(word in question for word in ("排序", "前", "后")),
        "order_direction": "desc" if any(word in q_lower for word in ("desc", "descending", "highest", "top")) else "asc",
        "requires_aggregation": any(
            word in q_lower for word in ("count", "sum", "avg", "average", "max", "min", "total")
        ) or any(word in question for word in ("统计", "汇总", "平均", "总计", "最大", "最小")),
        "requested_limit": None,
        "mentioned_columns": _find_schema_columns(schema_text, question),
    }

    limit_match = re.search(r"\btop\s*(\d+)\b", q_lower) or re.search(r"前\s*(\d+)\s*(条|名|个)?", question)
    if limit_match:
        plan["requested_limit"] = int(limit_match.group(1))

    reasoning_parts: List[str] = []
    if plan["requires_distinct"]:
        reasoning_parts.append("Question asks for distinct/unique values.")
    if plan["requires_join"]:
        reasoning_parts.append("Question appears to require multi-table joins.")
    if plan["requires_ordering"]:
        reasoning_parts.append(f"Question asks for ordered results ({plan['order_direction']}).")
    if plan["requires_aggregation"]:
        reasoning_parts.append("Question asks for aggregation or summary metrics.")
    if plan["requested_limit"] is not None:
        reasoning_parts.append(f"Question asks for a limited result set (top {plan['requested_limit']}).")
    if plan["mentioned_columns"]:
        reasoning_parts.append(f"Likely relevant columns: {', '.join(plan['mentioned_columns'])}.")

    plan["reasoning"] = " ".join(reasoning_parts) if reasoning_parts else "Default select-query planning."
    return plan


def _find_schema_columns(schema_text: str, question: str) -> List[str]:
    lines = schema_text.splitlines()
    question_lower = question.lower()
    matches: List[str] = []
    for line in lines:
        m = re.search(r'"([^"]+)"', line)
        if not m:
            continue
        column = m.group(1)
        column_lower = column.lower()
        variants = {column_lower, f"{column_lower}s"}
        if column_lower.endswith("y") and len(column_lower) > 1:
            variants.add(column_lower[:-1] + "ies")
        if any(variant in question_lower for variant in variants):
            matches.append(column)
    return matches[:10]

