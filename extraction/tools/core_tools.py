"""Claude SDK MCP wrappers around the migrated extraction core utilities."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence

import pandas as pd
from claude_agent_sdk import create_sdk_mcp_server, tool

from extraction.core.error_utils import classify_error
from extraction.core.native_engine import load_native_tables
from extraction.core.planning import analyze_question
from extraction.core.retrieval import build_retrieval_context
from extraction.core.routing import route_query
from extraction.core.schema import build_schema_context
from extraction.core.tooling import execute_sql_payload
from extraction.core.validation import validate_candidate_sql


def _ok(payload: Dict[str, Any]) -> Dict[str, Any]:
    return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, default=str)}]}


def _err(payload: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, default=str)}],
        "isError": True,
    }


def _safe_name(name: str) -> str:
    cleaned = re.sub(r"\W+", "_", str(name or "table")).strip("_")
    return cleaned or "table"


def _json_compact(payload: Dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, default=str, separators=(",", ":"))


def _preview_rows(rows: List[Dict[str, Any]], limit: int) -> List[Dict[str, Any]]:
    return rows[: max(0, limit)]


def _column_profile(df: pd.DataFrame, *, sample_values: int) -> List[Dict[str, Any]]:
    profiles: List[Dict[str, Any]] = []
    for column in df.columns:
        series = df[column]
        item: Dict[str, Any] = {"name": str(column), "dtype": str(series.dtype)}
        values = series.dropna().astype(str).head(max(0, sample_values)).tolist()
        if values:
            item["sample_values"] = values
        profiles.append(item)
    return profiles


def _semantic_hints(spec: Dict[str, Any]) -> List[Dict[str, str]]:
    hints = spec.get("column_hints")
    if not isinstance(hints, list):
        return []
    cleaned: List[Dict[str, str]] = []
    for hint in hints:
        if not isinstance(hint, dict):
            continue
        meaning = str(hint.get("meaning") or "").strip()
        column = str(hint.get("column") or "").strip()
        if meaning and column:
            cleaned.append({"meaning": meaning, "column": column})
    return cleaned


def _table_profiles(datasource_specs: Sequence[Dict[str, Any]], *, sample_values: int) -> List[Dict[str, Any]]:
    profiles: List[Dict[str, Any]] = []
    for spec in datasource_specs:
        name = _safe_name(str(spec.get("name") or spec.get("id") or "table"))
        try:
            table_frames = load_native_tables([spec])
            table_name, df = next(iter(table_frames.items()))
            row = {
                "name": str(table_name or name),
                "type": spec.get("type"),
                "rows": int(len(df)),
                "columns": _column_profile(df, sample_values=sample_values),
            }
            hints = _semantic_hints(spec)
            if hints:
                row["semantic_column_hints"] = hints
            profiles.append(row)
        except Exception as exc:
            profiles.append({"name": name, "type": spec.get("type"), "error": str(exc)})
    return profiles


def _tokens(text: str) -> set[str]:
    return {x.lower() for x in re.findall(r"[A-Za-z0-9_]+", text or "") if len(x) > 1}


def rank_datasources(
    datasource_specs: Sequence[Dict[str, Any]],
    *,
    question: str,
    required_columns: Sequence[str],
    sample_values: int,
) -> List[Dict[str, Any]]:
    query_tokens = _tokens(question + " " + " ".join(map(str, required_columns)))
    scores: List[Dict[str, Any]] = []
    for idx, spec in enumerate(datasource_specs):
        name = str(spec.get("name") or spec.get("id") or "")
        score = 0.0
        reasons: List[str] = []
        name_hits = len(_tokens(name) & query_tokens)
        if name_hits:
            score += name_hits * 4.0
            reasons.append(f"name_hits={name_hits}")
        try:
            table_frames = load_native_tables([spec])
            _table_name, df = next(iter(table_frames.items()))
            column_hits = 0
            sample_hits = 0
            for column in df.columns:
                column_hits += len(_tokens(str(column)) & query_tokens)
                for value in df[column].dropna().astype(str).head(sample_values).tolist():
                    if _tokens(value) & query_tokens:
                        sample_hits += 1
            if column_hits:
                score += column_hits * 3.0
                reasons.append(f"column_hits={column_hits}")
            if sample_hits:
                score += min(sample_hits, 8)
                reasons.append(f"sample_hits={sample_hits}")
        except Exception as exc:
            reasons.append(f"inspect_error={str(exc)[:80]}")
        scores.append({"index": idx, "name": name, "score": round(score, 3), "reasons": reasons})
    return sorted(scores, key=lambda item: item["score"], reverse=True)


@dataclass
class CoreToolContext:
    question: str
    datasource_specs: Sequence[Dict[str, Any]]
    required_columns: Sequence[str] = field(default_factory=list)
    preview_rows: int = 3
    sample_values: int = 2

    schema_context: Dict[str, Any] = field(init=False)
    sql_history: List[Dict[str, Any]] = field(default_factory=list, init=False)
    last_success: Optional[Dict[str, Any]] = field(default=None, init=False)
    last_sql: str = ""
    last_error: str = ""

    def __post_init__(self) -> None:
        self.schema_context = build_schema_context(self.datasource_specs)
        self.schema_context["tables"] = _table_profiles(
            self.datasource_specs,
            sample_values=self.sample_values,
        )
        self.schema_context["required_columns"] = list(self.required_columns)
        self.schema_context["instructions"] = [
            "Use only listed tables and columns.",
            "Required columns are output aliases; use AS to match them exactly.",
            "Infer dirty column meaning from names, dtype, sample values, and join hints.",
            "If semantic_column_hints appear, they are assisted-ablation metadata.",
        ]

    def state_for_sql(self, sql: str = "") -> Dict[str, Any]:
        routing_decision = route_query(
            {
                "question": self.question,
                "datasource_specs": list(self.datasource_specs),
            }
        )
        analysis_plan = analyze_question(
            {
                "question": self.question,
                "datasource_specs": list(self.datasource_specs),
                "schema_context": self.schema_context,
            }
        )
        retrieval_context = build_retrieval_context(
            {
                "question": self.question,
                "datasource_specs": list(self.datasource_specs),
                "schema_context": self.schema_context,
                "analysis_plan": analysis_plan,
                "routing_decision": routing_decision,
            }
        )
        return {
            "question": self.question,
            "datasource_specs": list(self.datasource_specs),
            "schema_text": self.schema_context.get("schema_text", ""),
            "schema_context": self.schema_context,
            "output_mode": "data",
            "data_format": "csv",
            "analysis_plan": analysis_plan,
            "routing_decision": routing_decision,
            "retrieval_context": retrieval_context,
            "sql_history": list(self.sql_history),
            "candidate_sql": sql,
            "last_sql": self.last_sql or sql,
            "last_sql_error": self.last_error or None,
            "error_count": sum(1 for item in self.sql_history if not item.get("success")),
        }

    def inline_schema_text(self) -> str:
        return _json_compact(self.schema_payload())

    def schema_payload(self) -> Dict[str, Any]:
        return {
            "schema_text": self.schema_context.get("schema_text", ""),
            "join_hints": list(self.schema_context.get("join_hints", []) or []),
            "tables": list(self.schema_context.get("tables", []) or []),
            "required_columns": list(self.required_columns),
            "instructions": list(self.schema_context.get("instructions", []) or []),
        }

    def execute_sql(self, sql: str) -> Dict[str, Any]:
        sql = str(sql or "").strip().rstrip(";")
        validation = validate_candidate_sql(self.state_for_sql(sql))
        if not validation.get("valid"):
            return self._record_failure(
                sql,
                str(validation.get("error_type") or "validation_error"),
                str(validation.get("error_message") or "SQL validation failed."),
            )
        try:
            payload = execute_sql_payload(self.datasource_specs, sql)
        except Exception as exc:
            classified = classify_error(str(exc))
            return self._record_failure(
                sql,
                str(classified.get("error_type") or "execution_error"),
                str(exc),
            )

        rows = payload.get("data") or []
        result = {
            "success": True,
            "sql": sql,
            "row_count": int(payload.get("row_count") or 0),
            "columns": [str(col) for col in payload.get("columns") or []],
            "preview": _preview_rows(rows, self.preview_rows),
            "warnings": validation.get("warnings") or [],
        }
        self.last_sql = sql
        self.last_error = ""
        self.sql_history.append({**result, "source": "core_execute_sql"})
        self.last_success = {
            "sql": sql,
            "data": rows,
            "columns": result["columns"],
            "row_count": result["row_count"],
        }
        return _ok(result)

    def diagnose(self) -> Dict[str, Any]:
        if not self.last_success:
            return {
                "success": False,
                "diagnosis": "No successful SQL execution yet.",
                "last_error": self.last_error,
                "sql_history": self.sql_history[-3:],
            }
        columns = [str(c) for c in self.last_success.get("columns") or []]
        required = [str(c) for c in self.required_columns or []]
        missing = [col for col in required if col not in columns]
        row_count = int(self.last_success.get("row_count") or 0)
        hints: List[str] = []
        if missing:
            hints.append(f"Missing required output aliases: {missing}.")
        if row_count == 0:
            hints.append("Last SQL returned zero rows; re-check filters, joins, and datasource selection.")
        if not hints:
            hints.append("Last SQL executed; verify row count and selected columns against the question.")
        return {
            "success": True,
            "last_sql": self.last_success.get("sql"),
            "row_count": row_count,
            "columns": columns,
            "diagnosis": hints,
        }

    def _record_failure(self, sql: str, error_type: str, error: str) -> Dict[str, Any]:
        self.last_sql = sql or self.last_sql
        self.last_error = error
        item = {
            "success": False,
            "sql": sql,
            "error_type": error_type,
            "error": error,
            "source": "core_execute_sql",
        }
        self.sql_history.append(item)
        return _err(item)


def build_core_mcp_server(ctx: CoreToolContext) -> Any:
    @tool("analyze_question", "Analyze query intent such as join, aggregation, ordering, distinct, and limit.", {})
    async def analyze_question_tool(args: Dict[str, Any]) -> Dict[str, Any]:
        _ = args
        return _ok(ctx.state_for_sql("").get("analysis_plan", {}))

    @tool("get_schema_context", "Return schema text, table profiles, samples, and join hints.", {})
    async def get_schema_context(args: Dict[str, Any]) -> Dict[str, Any]:
        _ = args
        return _ok(ctx.schema_payload())

    @tool("rank_datasources", "Rank datasources using only fair schema/sample information.", {})
    async def rank_datasources_tool(args: Dict[str, Any]) -> Dict[str, Any]:
        _ = args
        return _ok(
            {
                "ranked_datasources": rank_datasources(
                    ctx.datasource_specs,
                    question=ctx.question,
                    required_columns=ctx.required_columns,
                    sample_values=ctx.sample_values,
                )
            }
        )

    @tool("suggest_join_hints", "Return deterministic join hints inferred from column names and value overlap.", {})
    async def suggest_join_hints(args: Dict[str, Any]) -> Dict[str, Any]:
        _ = args
        return _ok({"join_hints": list(ctx.schema_context.get("join_hints", []) or [])})

    @tool("validate_sql", "Validate SQL safety and return non-fatal planning warnings.", {"sql": str})
    async def validate_sql(args: Dict[str, Any]) -> Dict[str, Any]:
        sql = str(args.get("sql", "") or "")
        return _ok(validate_candidate_sql(ctx.state_for_sql(sql)))

    @tool("execute_sql", "Validate and execute read-only SQL against the datasources.", {"sql": str})
    async def execute_sql(args: Dict[str, Any]) -> Dict[str, Any]:
        return ctx.execute_sql(str(args.get("sql", "") or ""))

    @tool("diagnose_sql_result", "Diagnose the most recent SQL result using required columns and runtime metadata.", {})
    async def diagnose_sql_result(args: Dict[str, Any]) -> Dict[str, Any]:
        _ = args
        return _ok(ctx.diagnose())

    return create_sdk_mcp_server(
        name="table_sql",
        version="2.0.0",
        tools=[
            analyze_question_tool,
            get_schema_context,
            rank_datasources_tool,
            suggest_join_hints,
            validate_sql,
            execute_sql,
            diagnose_sql_result,
        ],
    )

