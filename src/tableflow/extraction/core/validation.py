from __future__ import annotations

import re
from typing import Dict, List

from tableflow.extraction.core.state import InternalAgentState


def validate_candidate_sql(state: InternalAgentState) -> Dict[str, object]:
    question = state["question"]
    sql = (state.get("candidate_sql") or "").strip()
    q_lower = question.lower()
    sql_upper = sql.upper()

    if not sql:
        return {"valid": False, "error_type": "empty_sql", "error_message": "Empty SQL generated."}

    if not re.match(r"^\s*(SELECT|WITH)\b", sql_upper, flags=re.IGNORECASE):
        return {
            "valid": False,
            "error_type": "syntax_error",
            "error_message": "Only SELECT/WITH read-only SQL is allowed.",
        }

    dangerous_keywords = ["INSERT", "UPDATE", "DELETE", "DROP", "ALTER", "TRUNCATE"]
    if any(keyword in sql_upper for keyword in dangerous_keywords):
        return {
            "valid": False,
            "error_type": "syntax_error",
            "error_message": "Dangerous non-read SQL detected.",
        }

    warnings: List[str] = []
    if ("distinct" in q_lower or "unique" in q_lower) and "DISTINCT" not in sql_upper:
        warnings.append("Question may request distinct values, but SQL has no DISTINCT.")

    if any(keyword in q_lower for keyword in ["sorted", "alphabetical", "alphabetically", "descending", "ascending"]):
        if "ORDER BY" not in sql_upper:
            warnings.append("Question may request ordering, but SQL has no ORDER BY.")

    datasource_count = len(state.get("datasource_specs", []))
    if datasource_count > 1 and "JOIN" not in sql_upper:
        warnings.append("Multiple datasources are available; verify whether a JOIN is required.")

    return {"valid": True, "error_type": None, "error_message": "", "warnings": warnings}

