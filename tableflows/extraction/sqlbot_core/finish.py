from __future__ import annotations

from typing import Dict, Any

from tableflows.extraction.sqlbot_core.state import InternalAgentState


def build_final_output(state: InternalAgentState) -> Dict[str, Any]:
    final_answer = state.get("final_answer")
    if not final_answer:
        result = state.get("query_result_data") or {}
        rows = result.get("data") or []
        row_count = int(result.get("row_count", len(rows) if rows else 0))
        columns = result.get("columns") or []
        if state.get("output_mode") == "qa":
            if row_count == 0:
                final_answer = "No matching records were found."
            elif row_count == 1 and len(columns) == 1:
                final_answer = f"{columns[0]} = {rows[0].get(columns[0])}"
            else:
                final_answer = f"Found {row_count} rows for the query."
        else:
            final_answer = f"Retrieved {row_count} rows."
    final_answer = final_answer or "Unable to generate answer."
    return {"final_answer": final_answer}
