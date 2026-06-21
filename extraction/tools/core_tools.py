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


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()


def _dtype_kind(dtype: str, samples: Sequence[str]) -> str:
    dtype_l = str(dtype or "").lower()
    sample_text = " ".join(map(str, samples[:5])).lower()
    if "date" in dtype_l or re.search(r"\b\d{4}[-/]\d{1,2}[-/]\d{1,2}\b", sample_text):
        return "date"
    if any(x in dtype_l for x in ("int", "float", "double", "decimal")):
        return "numeric"
    if re.search(r"\b\d+(\.\d+)?\b", sample_text) and any(x in sample_text for x in ("$", "%", ".")):
        return "numeric"
    if any(x in sample_text for x in ("yes", "no", "true", "false")):
        return "boolean_or_category"
    return "text_or_category"


def _meaning_tokens(text: str) -> set[str]:
    base = _tokens(text.replace("_", " "))
    aliases = {
        "id": {"id", "identifier", "key", "code"},
        "name": {"name", "title", "label"},
        "date": {"date", "time", "year", "month", "day"},
        "amount": {"amount", "price", "cost", "total", "sum", "value", "sales", "revenue"},
        "count": {"count", "number", "qty", "quantity", "num"},
        "location": {"location", "address", "place", "site", "airport", "city", "country", "nation"},
        "country": {"country", "nation"},
        "city": {"city", "town"},
        "status": {"status", "state", "type", "category"},
        "aircraft": {"aircraft", "plane", "airplane", "flight", "model", "fleet"},
    }
    expanded = set(base)
    for token in list(base):
        for group in aliases.values():
            if token in group:
                expanded.update(group)
    return expanded


def _column_semantic_candidates(
    datasource_specs: Sequence[Dict[str, Any]],
    *,
    question: str,
    required_columns: Sequence[str],
    sample_values: int,
) -> List[Dict[str, Any]]:
    query_tokens = _meaning_tokens(question)
    required = [str(col) for col in required_columns or []]
    rows: List[Dict[str, Any]] = []
    for spec in datasource_specs:
        source_name = str(spec.get("name") or spec.get("id") or "")
        try:
            table_frames = load_native_tables([spec])
        except Exception:
            continue
        for table_name, df in table_frames.items():
            for column in df.columns:
                series = df[column]
                samples = series.dropna().astype(str).head(max(1, sample_values)).tolist()
                column_tokens = _meaning_tokens(str(column))
                dtype_kind = _dtype_kind(str(series.dtype), samples)
                sample_tokens = _meaning_tokens(" ".join(samples))
                best_required = ""
                best_req_score = 0.0
                best_req_evidence: List[str] = []
                for req in required:
                    req_tokens = _meaning_tokens(req)
                    score = 0.0
                    evidence: List[str] = []
                    overlap = req_tokens & column_tokens
                    if overlap:
                        score += 0.45 + 0.08 * len(overlap)
                        evidence.append("required_name_overlap=" + ",".join(sorted(overlap)))
                    sample_overlap = req_tokens & sample_tokens
                    if sample_overlap:
                        score += 0.15
                        evidence.append("sample_overlap=" + ",".join(sorted(sample_overlap)))
                    req_norm = _norm(req)
                    col_norm = _norm(str(column))
                    if req_norm and (req_norm in col_norm or col_norm in req_norm):
                        score += 0.3
                        evidence.append("normalized_substring")
                    if ("date" in req_tokens or "time" in req_tokens) and dtype_kind == "date":
                        score += 0.2
                        evidence.append("date_dtype_or_sample")
                    if req_tokens & {"amount", "price", "cost", "total", "sum", "value", "sales", "revenue", "count", "qty", "quantity", "number"} and dtype_kind == "numeric":
                        score += 0.15
                        evidence.append("numeric_dtype")
                    if req_tokens & {"location", "address", "place", "site", "airport", "city", "country", "nation"}:
                        if any("," in sample or sample.istitle() for sample in samples[:3]):
                            score += 0.12
                            evidence.append("location_like_samples")
                    if req_tokens & {"aircraft", "plane", "airplane", "flight", "model", "fleet"}:
                        if any(re.search(r"[A-Za-z].*\d|\d.*[A-Za-z]", sample) for sample in samples[:5]):
                            score += 0.12
                            evidence.append("model_like_samples")
                    if score > best_req_score:
                        best_required = req
                        best_req_score = score
                        best_req_evidence = evidence
                question_overlap = query_tokens & (column_tokens | sample_tokens)
                if question_overlap:
                    best_req_score += min(0.2, 0.04 * len(question_overlap))
                    best_req_evidence.append("question_overlap=" + ",".join(sorted(question_overlap)[:6]))
                confidence = round(max(0.0, min(1.0, best_req_score)), 3)
                if confidence >= 0.75:
                    risk = "low"
                elif confidence >= 0.45:
                    risk = "medium"
                else:
                    risk = "high"
                rows.append(
                    {
                        "source": source_name or str(table_name),
                        "table": str(table_name),
                        "physical_column": str(column),
                        "dtype": str(series.dtype),
                        "sample_values": samples[:sample_values],
                        "matched_required_column": best_required,
                        "likely_meaning": best_required or ", ".join(sorted(column_tokens)[:4]) or str(column),
                        "confidence": confidence,
                        "evidence": best_req_evidence[:6],
                        "risk": risk,
                        "dtype_kind": dtype_kind,
                    }
                )
    rows.sort(key=lambda item: (float(item.get("confidence") or 0), item.get("risk") == "low"), reverse=True)
    return rows


def infer_column_semantics(
    datasource_specs: Sequence[Dict[str, Any]],
    *,
    question: str,
    required_columns: Sequence[str],
    sample_values: int,
) -> List[Dict[str, Any]]:
    candidates = _column_semantic_candidates(
        datasource_specs,
        question=question,
        required_columns=required_columns,
        sample_values=sample_values,
    )
    required = [str(col) for col in required_columns or []]
    if not required:
        return candidates[:30]
    chosen: List[Dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for req in required:
        matched = [row for row in candidates if row.get("matched_required_column") == req]
        for row in matched[:5]:
            key = (str(row.get("source")), str(row.get("table")), str(row.get("physical_column")))
            if key not in seen:
                chosen.append(row)
                seen.add(key)
    for row in candidates:
        if len(chosen) >= 40:
            break
        key = (str(row.get("source")), str(row.get("table")), str(row.get("physical_column")))
        if key not in seen:
            chosen.append(row)
            seen.add(key)
    return chosen


def _join_candidates_for_frames(frames: Dict[str, pd.DataFrame]) -> List[Dict[str, Any]]:
    candidates: List[Dict[str, Any]] = []
    names = list(frames.keys())
    for i, left_name in enumerate(names):
        left = frames[left_name]
        for right_name in names[i + 1 :]:
            right = frames[right_name]
            for left_col in left.columns:
                left_tokens = _meaning_tokens(str(left_col))
                for right_col in right.columns:
                    right_tokens = _meaning_tokens(str(right_col))
                    overlap = left_tokens & right_tokens
                    if str(left_col).lower() == str(right_col).lower() or overlap:
                        candidates.append(
                            {
                                "left": str(left_name),
                                "left_column": str(left_col),
                                "right": str(right_name),
                                "right_column": str(right_col),
                                "evidence": "name_overlap=" + ",".join(sorted(overlap)) if overlap else "exact_name",
                            }
                        )
    return candidates[:12]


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
        risks: List[str] = []
        join_candidates: List[Dict[str, Any]] = []
        name_hits = len(_tokens(name) & query_tokens)
        if name_hits:
            score += name_hits * 4.0
            reasons.append(f"name_hits={name_hits}")
        try:
            table_frames = load_native_tables([spec])
            _table_name, df = next(iter(table_frames.items()))
            column_hits = 0
            sample_hits = 0
            dtype_hits = 0
            id_like_cols = 0
            for column in df.columns:
                col_tokens = _tokens(str(column))
                column_hits += len(col_tokens & query_tokens)
                if col_tokens & {"id", "key", "code"} or str(column).lower().endswith("_id"):
                    id_like_cols += 1
                dtype_kind = _dtype_kind(str(df[column].dtype), df[column].dropna().astype(str).head(sample_values).tolist())
                if dtype_kind == "date" and query_tokens & {"date", "time", "year", "month", "day"}:
                    dtype_hits += 1
                if dtype_kind == "numeric" and query_tokens & {"amount", "total", "sum", "count", "price", "cost", "value"}:
                    dtype_hits += 1
                for value in df[column].dropna().astype(str).head(sample_values).tolist():
                    if _tokens(value) & query_tokens:
                        sample_hits += 1
            if column_hits:
                score += column_hits * 3.0
                reasons.append(f"column_hits={column_hits}")
            if sample_hits:
                score += min(sample_hits, 8)
                reasons.append(f"sample_hits={sample_hits}")
            if dtype_hits:
                score += dtype_hits * 1.5
                reasons.append(f"dtype_hits={dtype_hits}")
            if required_columns:
                lower_cols = {_norm(str(c)) for c in df.columns}
                req_hits = 0
                for col in required_columns:
                    req_norm = _norm(str(col))
                    if req_norm in lower_cols or any(req_norm and req_norm in c for c in lower_cols):
                        req_hits += 1
                if req_hits:
                    score += req_hits * 5.0
                    reasons.append(f"required_hits={req_hits}")
            row_count = int(len(df))
            if row_count == 0:
                risks.append("empty_table")
                score -= 5
            elif row_count < 3:
                risks.append("very_small_table")
            if id_like_cols:
                reasons.append(f"id_like_columns={id_like_cols}")
            role = "fact" if row_count >= 20 and len(df.columns) >= 3 else "lookup"
            if column_hits == 0 and sample_hits == 0 and name_hits == 0:
                role = "distractor"
                risks.append("no_question_overlap")
            if id_like_cols and row_count < 2000:
                role = "dimension" if role != "distractor" else role
        except Exception as exc:
            reasons.append(f"inspect_error={str(exc)[:80]}")
            role = "unknown"
            risks.append("inspect_error")
        scores.append(
            {
                "index": idx,
                "name": name,
                "score": round(score, 3),
                "likely_role": role,
                "selected_reason": reasons[:8],
                "excluded_reason": risks[:6],
                "join_candidates": join_candidates,
                "risk": "high" if risks else ("medium" if score <= 0 else "low"),
                "reasons": reasons,
            }
        )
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

    def semantic_payload(self) -> Dict[str, Any]:
        candidates = infer_column_semantics(
            self.datasource_specs,
            question=self.question,
            required_columns=self.required_columns,
            sample_values=self.sample_values,
        )
        return {
            "candidates": candidates,
            "fairness_note": (
                "Candidates are inferred only from exposed table names, physical column names, "
                "dtypes, row counts, and sample values. No benchmark column mapping is used."
            ),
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
        sql = str(self.last_success.get("sql") or "")
        sql_lower = sql.lower()
        hints: List[str] = []
        repair_reason = ""
        if missing:
            hints.append(f"Missing required output aliases: {missing}.")
            repair_reason = "required_alias_mismatch"
        if row_count == 0:
            hints.extend(
                [
                    "Last SQL returned zero rows; check whether WHERE filters are too strict.",
                    "If the query joins tables, check whether the join key or join type filters out all rows.",
                    "For string filters, check casing, whitespace, abbreviations, and sample values before relaxing.",
                ]
            )
            repair_reason = repair_reason or "empty_result"
        if " join " in sql_lower and "distinct" not in sql_lower:
            hints.append("Join query may duplicate rows; consider DISTINCT or grouping if the question asks unique entities.")
        if any(word in self.question.lower() for word in ("distinct", "unique")) and "distinct" not in sql_lower:
            hints.append("Question asks for distinct/unique values; verify whether SELECT DISTINCT is required.")
        if any(word in self.question.lower() for word in ("top", "highest", "lowest", "first", "last")) and "order by" not in sql_lower:
            hints.append("Question appears order-sensitive; verify ORDER BY and LIMIT.")
        if required and not missing:
            hints.append("Required output aliases are present; verify values, row count, ordering, and aggregation grain.")
        if not hints:
            hints.append("Last SQL executed; verify row count and selected columns against the question.")
        payload = {
            "success": True,
            "last_sql": self.last_success.get("sql"),
            "row_count": row_count,
            "columns": columns,
            "diagnosis": hints,
            "repair_reason": repair_reason or "verify_result",
        }
        if self.sql_history:
            self.sql_history[-1]["diagnosis"] = hints
            self.sql_history[-1]["repair_reason"] = payload["repair_reason"]
        return payload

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


def build_core_mcp_server(ctx: CoreToolContext, tool_names: Optional[set[str]] = None) -> Any:
    def enabled(name: str) -> bool:
        return tool_names is None or f"mcp__table_sql__{name}" in tool_names or name in tool_names

    @tool("analyze_question", "Analyze query intent such as join, aggregation, ordering, distinct, and limit.", {})
    async def analyze_question_tool(args: Dict[str, Any]) -> Dict[str, Any]:
        _ = args
        return _ok(ctx.state_for_sql("").get("analysis_plan", {}))

    @tool("get_schema_context", "Return schema text, table profiles, samples, and join hints.", {})
    async def get_schema_context(args: Dict[str, Any]) -> Dict[str, Any]:
        _ = args
        return _ok(ctx.schema_payload())

    @tool("infer_column_semantics", "Infer physical column meanings from fair schema, dtype, and sample values.", {})
    async def infer_column_semantics_tool(args: Dict[str, Any]) -> Dict[str, Any]:
        _ = args
        return _ok(ctx.semantic_payload())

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

    all_tools = [
        ("analyze_question", analyze_question_tool),
        ("get_schema_context", get_schema_context),
        ("infer_column_semantics", infer_column_semantics_tool),
        ("rank_datasources", rank_datasources_tool),
        ("suggest_join_hints", suggest_join_hints),
        ("validate_sql", validate_sql),
        ("execute_sql", execute_sql),
        ("diagnose_sql_result", diagnose_sql_result),
    ]
    selected_tools = [tool_obj for name, tool_obj in all_tools if enabled(name)]
    return create_sdk_mcp_server(
        name="table_sql",
        version="2.0.0",
        tools=selected_tools,
    )
