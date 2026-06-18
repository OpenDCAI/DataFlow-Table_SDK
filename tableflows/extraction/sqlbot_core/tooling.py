from __future__ import annotations

from typing import Any, Dict, Sequence

import pandas as pd

from tableflows.extraction.utils.native_engine import execute_native_sql


def get_schema_payload(schema_context: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "schema_text": schema_context.get("schema_text", ""),
        "join_hints": list(schema_context.get("join_hints", []) or []),
    }


def execute_sql_payload(datasource_specs: Sequence[Dict[str, Any]], sql: str) -> Dict[str, Any]:
    result_df = execute_native_sql(datasource_specs, sql).reset_index(drop=True)
    rows = result_df.to_dict(orient="records")
    return {
        "dataframe": result_df,
        "data": rows,
        "columns": list(result_df.columns),
        "row_count": len(result_df),
    }


def build_export_payload(result_df: pd.DataFrame, output_mode: str, data_format: str) -> Dict[str, Any] | None:
    rows = result_df.to_dict(orient="records")
    if output_mode != "data":
        return None

    if data_format == "csv":
        return {
            "format": "csv",
            "content": result_df.to_csv(index=False, lineterminator="\n"),
            "data": rows,
            "columns": list(result_df.columns),
            "row_count": len(result_df),
        }

    return {
        "format": data_format,
        "data": rows,
        "columns": list(result_df.columns),
        "row_count": len(result_df),
    }
