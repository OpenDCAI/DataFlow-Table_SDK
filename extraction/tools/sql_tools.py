"""In-process MCP tools for structured data extraction.

The tools intentionally expose only schema inspection and read-only SQL
execution. They do not provide arbitrary Python or shell execution.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import duckdb
import pandas as pd
from claude_agent_sdk import create_sdk_mcp_server, tool


READ_ONLY_SQL_RE = re.compile(r"^\s*(select|with)\b", re.IGNORECASE | re.DOTALL)
MAX_PREVIEW_ROWS = 10
MAX_SAMPLE_VALUES = 4
MAX_SCHEMA_COLUMNS_PER_TABLE = 80


def _ok(payload: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "content": [
            {"type": "text", "text": json.dumps(payload, ensure_ascii=False, default=str)}
        ]
    }


def _err(payload: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "content": [
            {"type": "text", "text": json.dumps(payload, ensure_ascii=False, default=str)}
        ],
        "isError": True,
    }


def _safe_name(name: str) -> str:
    cleaned = re.sub(r"\W+", "_", str(name or "table")).strip("_")
    return cleaned or "table"


def _read_sqlite_table(path: Path, table: str) -> pd.DataFrame:
    with sqlite3.connect(str(path)) as conn:
        return pd.read_sql_query(f'SELECT * FROM "{table}"', conn)


def _load_frame(spec: Dict[str, Any]) -> pd.DataFrame:
    typ = str(spec.get("type", "")).lower()
    cfg = spec.get("connection_config") or {}
    if typ == "sqlite":
        return _read_sqlite_table(Path(cfg["database_path"]), str(cfg["table_name"]))
    if typ == "csv":
        return pd.read_csv(Path(cfg["file_path"]))
    if typ == "parquet":
        return pd.read_parquet(Path(cfg["file_path"]))
    raise ValueError(f"unsupported datasource type: {typ}")


def _column_summary(
    df: pd.DataFrame,
    *,
    compact: bool = False,
    sample_values: int = MAX_SAMPLE_VALUES,
) -> List[Dict[str, Any]]:
    columns: List[Dict[str, Any]] = []
    for col in list(df.columns)[:MAX_SCHEMA_COLUMNS_PER_TABLE]:
        series = df[col]
        item: Dict[str, Any] = {
            "name": str(col),
            "dtype": str(series.dtype),
        }
        if not compact:
            item["non_null"] = int(series.notna().sum())
            item["unique"] = int(series.nunique(dropna=True)) if len(series) else 0
        values = series.dropna().astype(str).head(max(0, sample_values)).tolist()
        if values:
            item["sample_values"] = values
        columns.append(item)
    return columns


@dataclass
class SQLToolContext:
    question: str
    datasource_specs: Sequence[Dict[str, Any]]
    required_columns: Sequence[str] = field(default_factory=list)
    preview_rows: int = 3
    compact_schema: bool = True
    sample_values: int = 2

    schema: Dict[str, Any] = field(init=False)
    sql_history: List[Dict[str, Any]] = field(default_factory=list, init=False)
    last_success: Optional[Dict[str, Any]] = field(default=None, init=False)
    last_sql: str = ""
    last_error: str = ""

    def __post_init__(self) -> None:
        self.schema = self._build_schema()

    def _build_schema(self) -> Dict[str, Any]:
        tables: List[Dict[str, Any]] = []
        for spec in self.datasource_specs:
            table_name = _safe_name(spec.get("name") or spec.get("id"))
            try:
                df = _load_frame(spec)
                tables.append(
                    {
                        "name": table_name,
                        "type": spec.get("type"),
                        "rows": int(len(df)),
                        "columns": _column_summary(
                            df,
                            compact=self.compact_schema,
                            sample_values=self.sample_values,
                        ),
                        **_column_hints_payload(spec),
                    }
                )
            except Exception as exc:
                tables.append(
                    {
                        "name": table_name,
                        "type": spec.get("type"),
                        "error": str(exc),
                    }
                )
        return {
            "question": self.question,
            "required_columns": list(self.required_columns),
            "tables": tables,
            "instructions": [
                "Use only listed table and column names.",
                "Final SELECT aliases must exactly include required_columns when provided.",
                "When semantic_column_hints are present, write SQL with the hint column value; meaning is only an explanation.",
                "Do not invent columns; inspect dirty names through dtype and sample_values.",
                "If a query returns empty rows, make at most one targeted filter/join relaxation.",
                "For dirty column names, infer meaning from table name, dtype, and sample_values.",
            ],
        }

    def schema_tool_result(self) -> Dict[str, Any]:
        return _ok(self.schema)

    def inline_schema_text(self) -> str:
        return json.dumps(self.schema, ensure_ascii=False, default=str, separators=(",", ":"))

    def execute_tool_result(self, args: Dict[str, Any]) -> Dict[str, Any]:
        sql = str(args.get("sql", "") or "").strip().rstrip(";")
        if not sql:
            return self._record_failure("", "empty_sql", "SQL is empty")
        if not READ_ONLY_SQL_RE.match(sql):
            return self._record_failure(sql, "not_read_only", "Only SELECT/WITH SQL is allowed")

        con = duckdb.connect(database=":memory:")
        try:
            for spec in self.datasource_specs:
                name = _safe_name(spec.get("name") or spec.get("id"))
                con.register(name, _load_frame(spec))
            df = con.execute(sql).fetchdf()
        except Exception as exc:
            return self._record_failure(sql, _classify_sql_error(str(exc)), str(exc))
        finally:
            con.close()

        rows = df.astype(object).where(pd.notna(df), None).to_dict(orient="records")
        payload = {
            "success": True,
            "sql": sql,
            "row_count": int(len(df)),
            "columns": [str(c) for c in df.columns],
            "preview": rows[: self.preview_rows],
        }
        self.last_sql = sql
        self.last_error = ""
        self.sql_history.append({**payload, "source": "sql_tool"})
        if len(df) == 0:
            self.last_error = "Query executed successfully but returned zero rows."
        self.last_success = {
            "sql": sql,
            "data": rows,
            "columns": payload["columns"],
            "row_count": payload["row_count"],
        }
        return _ok(payload)

    def _record_failure(self, sql: str, error_type: str, message: str) -> Dict[str, Any]:
        self.last_sql = sql or self.last_sql
        self.last_error = message
        item = {
            "success": False,
            "sql": sql,
            "error_type": error_type,
            "error": message,
            "source": "sql_tool",
        }
        self.sql_history.append(item)
        return _err(item)


def _classify_sql_error(message: str) -> str:
    msg = message.lower()
    if "does not exist" in msg or "not found" in msg or "no such column" in msg:
        return "missing_column"
    if "syntax" in msg or "parser error" in msg:
        return "syntax_error"
    if "conversion" in msg or "type" in msg or "cast" in msg:
        return "type_mismatch"
    if "ambiguous" in msg:
        return "ambiguous_column"
    if "permission" in msg or "read-only" in msg:
        return "not_read_only"
    return "execution_error"


def _column_hints_payload(spec: Dict[str, Any]) -> Dict[str, Any]:
    hints = spec.get("column_hints")
    if not isinstance(hints, list) or not hints:
        return {}
    cleaned: List[Dict[str, str]] = []
    for hint in hints:
        if not isinstance(hint, dict):
            continue
        meaning = str(hint.get("meaning") or "").strip()
        column = str(hint.get("column") or "").strip()
        if meaning and column:
            cleaned.append({"meaning": meaning, "column": column})
    return {"semantic_column_hints": cleaned} if cleaned else {}


def build_sql_mcp_server(ctx: SQLToolContext, *, include_schema_tool: bool = True) -> Any:
    @tool("get_schema_context", "Return compact table schema, dtypes, samples, and extraction instructions.", {})
    async def get_schema_context(args: Dict[str, Any]) -> Dict[str, Any]:
        _ = args
        return ctx.schema_tool_result()

    @tool("execute_sql", "Validate and execute a read-only SQL query against the datasources.", {"sql": str})
    async def execute_sql(args: Dict[str, Any]) -> Dict[str, Any]:
        return ctx.execute_tool_result(args)

    return create_sdk_mcp_server(
        name="table_sql",
        version="1.0.0",
        tools=[get_schema_context, execute_sql] if include_schema_tool else [execute_sql],
    )
