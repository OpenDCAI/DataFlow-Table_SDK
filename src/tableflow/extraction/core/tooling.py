from __future__ import annotations

from typing import Any, Dict, Sequence

from tableflow.extraction.core.native_engine import execute_native_sql


def execute_sql_payload(datasource_specs: Sequence[Dict[str, Any]], sql: str) -> Dict[str, Any]:
    result_df = execute_native_sql(datasource_specs, sql).reset_index(drop=True)
    rows = result_df.to_dict(orient="records")
    return {
        "dataframe": result_df,
        "data": rows,
        "columns": list(result_df.columns),
        "row_count": len(result_df),
    }

