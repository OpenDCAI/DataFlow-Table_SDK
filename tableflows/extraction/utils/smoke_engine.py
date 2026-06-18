"""
Deterministic local fallback for extraction workflow.

This is intentionally lightweight and currently focuses on single-datasource
CSV-style retrieval tasks so we can validate the workflow without relying on an
external LLM service.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import pandas as pd


def _normalize_name(text: str) -> str:
    return "".join(ch for ch in (text or "").lower() if ch.isalnum())


def _to_python_scalar(value: Any) -> Any:
    if hasattr(value, "item"):
        try:
            return value.item()
        except Exception:
            return value
    return value


def _rows_from_dataframe(df: pd.DataFrame) -> List[Dict[str, Any]]:
    records = df.to_dict(orient="records")
    normalized = []
    for row in records:
        normalized.append({key: _to_python_scalar(value) for key, value in row.items()})
    return normalized


def _find_columns_in_question(columns: Sequence[str], question: str) -> List[str]:
    question_norm = _normalize_name(question)
    matched = []
    for column in columns:
        col_norm = _normalize_name(column)
        variants = {col_norm}
        if col_norm.endswith("y") and len(col_norm) > 1:
            variants.add(col_norm[:-1] + "ies")
        variants.add(col_norm + "s")

        if col_norm and any(variant in question_norm for variant in variants):
            matched.append(column)
    return matched


def _table_name_from_spec(spec: Dict[str, Any]) -> str:
    connection_config = spec.get("connection_config", {}) or {}
    if connection_config.get("table_name"):
        return str(connection_config["table_name"])
    file_path = connection_config.get("file_path", "")
    return Path(file_path).stem or str(spec.get("name", "data"))


def _load_dataframe(spec: Dict[str, Any]) -> pd.DataFrame:
    ds_type = str(spec.get("type", "")).lower()
    connection_config = spec.get("connection_config", {}) or {}
    file_path = connection_config.get("file_path")

    if ds_type != "csv" or not file_path:
        raise ValueError("Smoke extraction currently supports CSV datasources only.")

    return pd.read_csv(file_path)


@dataclass
class SmokeExecutionResult:
    success: bool
    final_answer: str
    last_sql: str
    sql_history: List[Dict[str, Any]]
    query_result_data: Optional[Dict[str, Any]]
    export_data: Optional[Dict[str, Any]]
    error: str = ""


def run_smoke_extraction(
    *,
    question: str,
    datasource_specs: Sequence[Dict[str, Any]],
    output_mode: str,
    data_format: str,
) -> Dict[str, Any]:
    if len(datasource_specs) != 1:
        raise ValueError("Smoke extraction currently supports exactly one datasource.")

    spec = datasource_specs[0]
    table_name = _table_name_from_spec(spec)
    df = _load_dataframe(spec)
    columns = list(df.columns)
    matched_columns = _find_columns_in_question(columns, question)

    question_lower = question.lower()
    result_df: pd.DataFrame
    sql: str

    if ("distinct" in question_lower or "unique" in question_lower) and matched_columns:
        target_column = matched_columns[0]
        result_df = pd.DataFrame(
            {
                target_column: sorted(
                    df[target_column].dropna().astype(str).drop_duplicates().tolist()
                )
            }
        )
        sql = f'SELECT DISTINCT "{target_column}" FROM "{table_name}" ORDER BY "{target_column}" ASC'
    elif "count" in question_lower and ("row" in question_lower or "record" in question_lower):
        result_df = pd.DataFrame([{"row_count": int(len(df))}])
        sql = f'SELECT COUNT(*) AS row_count FROM "{table_name}"'
    else:
        selected_columns = matched_columns or columns
        result_df = df[selected_columns].copy()
        cols_str = ", ".join(f'"{col}"' for col in selected_columns)
        if "sorted" in question_lower or "alphabetical" in question_lower or "alphabetically" in question_lower:
            sort_column = selected_columns[0]
            result_df = result_df.sort_values(by=sort_column, ascending=True, kind="stable")
            sql = f'SELECT {cols_str} FROM "{table_name}" ORDER BY "{sort_column}" ASC'
        else:
            sql = f'SELECT {cols_str} FROM "{table_name}"'

    result_df = result_df.reset_index(drop=True)
    rows = _rows_from_dataframe(result_df)
    query_result_data = {
        "data": rows,
        "columns": list(result_df.columns),
        "row_count": len(result_df),
    }

    export_data = None
    if output_mode == "data":
        if data_format == "csv":
            export_data = {
                "format": "csv",
                "content": result_df.to_csv(index=False, lineterminator="\n"),
                "data": rows,
                "columns": list(result_df.columns),
                "row_count": len(result_df),
            }
        else:
            export_data = {
                "format": data_format,
                "data": rows,
                "columns": list(result_df.columns),
                "row_count": len(result_df),
            }

    if output_mode == "qa":
        if len(result_df) == 1 and len(result_df.columns) == 1:
            final_answer = f"{result_df.columns[0]} = {result_df.iloc[0, 0]}"
        else:
            preview = json.dumps(rows[:5], ensure_ascii=False)
            final_answer = f"Retrieved {len(result_df)} rows from {table_name}. Preview: {preview}"
    else:
        final_answer = f"Retrieved {len(result_df)} rows from {table_name}."

    return {
        "success": True,
        "final_answer": final_answer,
        "last_sql": sql,
        "sql_history": [
            {
                "sql": sql,
                "success": True,
                "row_count": len(result_df),
                "source": "smoke",
            }
        ],
        "query_result_data": query_result_data,
        "export_data": export_data,
        "error": "",
    }
