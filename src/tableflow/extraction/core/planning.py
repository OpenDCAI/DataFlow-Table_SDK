from __future__ import annotations

import re
from typing import Any, Dict, List

from tableflow.extraction.core.state import InternalAgentState
from tableflow.extraction.core.query_contract import query_requirements


def analyze_question(state: InternalAgentState) -> Dict[str, Any]:
    question = state["question"]
    intent_text = re.sub(r'''"[^"]*"|(?<!\w)'[^']*'(?!\w)|`[^`]*`''', '', question)
    q_lower = intent_text.lower()
    requirements = query_requirements(question)
    schema_context = state.get("schema_context", {}) or {}
    schema_text = schema_context.get("schema_text", "")

    plan: Dict[str, Any] = {
        "requires_distinct": requirements['explicit_distinct'],
        # Availability of other tables is not evidence that this query needs them.
        "requires_join": True if re.search(r'\bjoin(?:s|ed|ing)?\b|关联|联结', intent_text, re.I) else None,
        "requires_ordering": requirements['explicit_order'] or requirements['explicit_limit'] is not None,
        "order_direction": "desc" if re.search(r'\b(?:desc|descending|highest|top)\b|降序', intent_text, re.I) else "asc",
        "requires_aggregation": bool(re.search(
            r'\b(?:counts?|counting|sums?|summation|avg|averages?|averaged|max|maximum|min|minimum|totals?)\b',
            q_lower,
        )) or any(word in intent_text for word in ("统计", "汇总", "平均", "总计", "最大", "最小")),
        "requested_limit": requirements['explicit_limit'],
        "mentioned_columns": _find_schema_columns(schema_text, question),
    }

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
        if any(re.search(r'(?<!\w)' + re.escape(variant) + r'(?!\w)', question_lower) for variant in variants):
            matches.append(column)
    return matches[:10]

