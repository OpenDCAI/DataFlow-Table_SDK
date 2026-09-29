"""OpenAI-compatible SQL extraction agent used for gateway diagnostics.

This backend keeps the same datasource tools and result schema as the Claude
SDK path, but performs the SQL repair loop directly through chat completions.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence

import requests

from ..config import ExtractionConfig
from ..tools.core_tools import CoreToolContext


GPT41_INPUT_PER_1M = 2.0
GPT41_OUTPUT_PER_1M = 8.0


def _json_from_text(text: str) -> Dict[str, Any]:
    text = (text or "").strip()
    if not text:
        return {}
    try:
        payload = json.loads(text)
        return payload if isinstance(payload, dict) else {}
    except Exception:
        pass
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    if fenced:
        try:
            payload = json.loads(fenced.group(1))
            return payload if isinstance(payload, dict) else {}
        except Exception:
            pass
    loose = re.search(r"\{.*\}", text, re.DOTALL)
    if loose:
        try:
            payload = json.loads(loose.group(0))
            return payload if isinstance(payload, dict) else {}
        except Exception:
            return {}
    return {}


def _tool_text(tool_result: Dict[str, Any]) -> str:
    content = tool_result.get("content") or []
    if content and isinstance(content[0], dict):
        return str(content[0].get("text") or "")
    return json.dumps(tool_result, ensure_ascii=False, default=str)


def _usage_cost(model: str, input_tokens: int, output_tokens: int) -> float:
    if model.startswith("gpt-4.1"):
        return round(input_tokens * GPT41_INPUT_PER_1M / 1_000_000 + output_tokens * GPT41_OUTPUT_PER_1M / 1_000_000, 8)
    return 0.0


@dataclass
class OpenAISQLAgent:
    config: ExtractionConfig
    api_base: Optional[str] = None
    api_key: Optional[str] = None
    validate_result_repair: bool = False

    def run(
        self,
        *,
        question: str,
        datasource_specs: Optional[Sequence[Dict[str, Any]]] = None,
        required_columns: Optional[Sequence[str]] = None,
        semantic_context: str = "",
        runtime: Optional[CoreToolContext] = None,
    ) -> Dict[str, Any]:
        if runtime is None:
            if datasource_specs is None:
                raise ValueError(
                    "datasource_specs are required when no SQL runtime is supplied."
                )
            ctx: CoreToolContext = CoreToolContext(
                question=question,
                datasource_specs=datasource_specs,
                required_columns=list(required_columns or []),
                semantic_context=str(semantic_context or ""),
                preview_rows=self.config.preview_rows,
                sample_values=self.config.sample_values,
            )
        else:
            ctx = runtime
        ctx.resolved_tool_policy = "direct_fast"
        schema_context = self._schema_context(ctx)
        planning_evidence = self._planning_evidence(ctx)
        usage_history: List[Dict[str, Any]] = []
        messages = [
            {
                "role": "system",
                "content": self._system_prompt(
                    str(schema_context.get("sql_dialect") or "duckdb")
                ),
            },
            {
                "role": "user",
                "content": (
                    "Question:\n"
                    f"{question}\n\n"
                    "Schema context JSON:\n"
                    f"{json.dumps(schema_context, ensure_ascii=False, default=str)}\n\n"
                    "Deterministic planning evidence JSON:\n"
                    f"{json.dumps(planning_evidence, ensure_ascii=False, default=str)}\n\n"
                    "Return JSON only."
                ),
            },
        ]
        final_payload: Dict[str, Any] = {}

        for attempt in range(max(1, self.config.max_turns)):
            response = self._chat(messages)
            usage_history.append(response["usage"])
            text = response["content"]
            final_payload = _json_from_text(text)
            sql = self._normalize_sql_aliases(
                str(final_payload.get("sql") or "").strip(),
                ctx.required_columns,
            )
            if not sql:
                messages.append({"role": "assistant", "content": text})
                messages.append(
                    {
                        "role": "user",
                        "content": "No SQL was returned. Return JSON with a non-empty sql field.",
                    }
                )
                continue

            result = ctx.execute_sql(sql)
            result_text = _tool_text(result)
            validation_error = self._validation_error(ctx) if self.validate_result_repair else ""
            if ctx.last_success and not validation_error:
                break

            messages.append({"role": "assistant", "content": text})
            if validation_error:
                feedback = validation_error
            else:
                feedback = f"SQL execution failed on attempt {attempt + 1}. Tool result JSON:\n{result_text}"
            messages.append(
                {
                    "role": "user",
                    "content": (
                        f"{feedback}\n\n"
                        "Repair the SQL using only listed tables/columns. Return JSON only."
                    ),
                }
            )

        usage_total = self._sum_usage(usage_history)
        if ctx.last_success:
            return {
                "success": True,
                "final_answer": str(final_payload.get("final_answer") or ""),
                "last_sql": ctx.last_success["sql"],
                "query_result_data": {
                    "data": ctx.last_success["data"],
                    "columns": ctx.last_success["columns"],
                    "row_count": ctx.last_success["row_count"],
                },
                "error": "",
                "generation_plan": self._generation_plan(final_payload),
                "sql_history": list(ctx.sql_history),
                "tool_call_history": list(ctx.tool_call_history),
                "semantic_judge_history": list(ctx.semantic_judge_history),
                "llm_usage_history": usage_history,
                "resolved_tool_policy": ctx.resolved_tool_policy,
                **usage_total,
            }
        return {
            "success": False,
            "final_answer": str(final_payload.get("final_answer") or ""),
            "last_sql": ctx.last_sql,
            "query_result_data": None,
            "error": ctx.last_error or "No successful SQL execution.",
            "generation_plan": self._generation_plan(final_payload),
            "sql_history": list(ctx.sql_history),
            "tool_call_history": list(ctx.tool_call_history),
            "semantic_judge_history": list(ctx.semantic_judge_history),
            "llm_usage_history": usage_history,
            "resolved_tool_policy": ctx.resolved_tool_policy,
            **usage_total,
        }

    @staticmethod
    def _generation_plan(payload: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "selected_tables": list(payload.get("selected_tables") or []),
            "column_bindings": dict(payload.get("column_bindings") or {}),
            "join_keys": list(payload.get("join_keys") or []),
            "confidence": payload.get("confidence"),
        }

    def _schema_context(self, ctx: CoreToolContext) -> Dict[str, Any]:
        schema = ctx.schema_payload()
        return {
            "required_columns": list(ctx.required_columns),
            "tables": list(schema.get("tables") or []),
            "join_hints": list(schema.get("join_hints") or [])[:16],
            "semantic_context": str(schema.get("semantic_context") or ""),
            "sql_dialect": str(schema.get("sql_dialect") or "duckdb"),
            "instructions": [
                "Required columns are output aliases, not necessarily physical columns.",
                "Use only physical table and column names listed in tables.",
                "Infer dirty physical columns from dtype, sample values, and planning evidence.",
                "Prefer joins supported by value overlap; do not join merely similar-looking names.",
                "When semantic_context is supplied, treat it as user-provided data documentation; do not invent rules beyond it.",
            ],
        }

    def _planning_evidence(self, ctx: CoreToolContext) -> Dict[str, Any]:
        mode = str(self.config.fast_context_mode or "adaptive").strip().lower()
        if mode == "off":
            return {}

        schema_payload = ctx.schema_payload()
        tables = [
            table
            for table in (schema_payload.get("tables") or [])
            if isinstance(table, dict)
        ]
        physical_columns = [
            str(column.get("name") or "")
            for table in tables
            for column in (table.get("columns") or [])
            if isinstance(column, dict)
        ]
        dirty_columns = [
            name
            for name in physical_columns
            if re.fullmatch(
                r"(?:k\d+|c\d+|col(?:umn)?[_-]?\d+|field[_-]?\d+|extra[_-]?\d+)",
                name,
                re.I,
            )
        ]
        ambiguous_schema = bool(dirty_columns) or len(tables) > 3
        aspects = ["intent"]
        if mode == "full" or ambiguous_schema:
            aspects.extend(["semantics", "datasources"])

        payload = ctx.prepare_query_context(aspects)
        evidence = payload.get("evidence") or {}
        semantics = evidence.get("semantics") or {}
        datasources = evidence.get("datasources") or {}
        datasource_set = datasources.get("datasource_set_evidence") or {}
        return {
            "recommended_plan": payload.get("recommended_plan_evidence") or {},
            "intent": evidence.get("intent") or {},
            "column_candidates": [
                {
                    key: row.get(key)
                    for key in (
                        "table",
                        "physical_column",
                        "matched_required_column",
                        "confidence",
                        "sample_values",
                        "risk",
                    )
                }
                for row in (semantics.get("column_candidates") or [])[:10]
                if isinstance(row, dict)
            ],
            "predicate_candidates": [
                {
                    key: row.get(key)
                    for key in (
                        "table",
                        "physical_column",
                        "operator",
                        "value",
                        "confidence",
                        "sample_values",
                    )
                }
                for row in (semantics.get("predicate_candidates") or [])[:8]
                if isinstance(row, dict)
            ],
            "selected_datasource_set": list(
                datasource_set.get("selected_datasource_set") or []
            )[:5],
            "join_candidates": list(
                datasource_set.get("join_candidates") or []
            )[:8],
            "join_hints": list(datasources.get("join_hints") or [])[:12],
            "evidence_is_advisory": True,
        }

    @staticmethod
    def _normalize_sql_aliases(
        sql: str,
        required_columns: Sequence[str],
    ) -> str:
        normalized = str(sql or "")
        for column in required_columns:
            alias = str(column or "").strip()
            if not alias or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", alias):
                continue
            quoted = '"' + alias.replace('"', '""') + '"'
            normalized = re.sub(
                rf"(?i)\bAS\s+{re.escape(alias)}(?=\s+FROM\b)",
                f"AS {quoted}",
                normalized,
            )
        return normalized

    def _chat(self, messages: List[Dict[str, str]]) -> Dict[str, Any]:
        api_key = self.api_key or os.getenv("OPENAI_API_KEY") or os.getenv("EVAL_API_KEY")
        if not api_key:
            raise RuntimeError("OpenAI-compatible backend requires OPENAI_API_KEY or EVAL_API_KEY.")
        api_base = (self.api_base or os.getenv("OPENAI_API_BASE") or os.getenv("EVAL_API_BASE") or "").rstrip("/")
        if not api_base:
            raise RuntimeError("OpenAI-compatible backend requires OPENAI_API_BASE or EVAL_API_BASE.")
        response = requests.post(
            api_base + "/chat/completions",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={
                "model": self.config.model_name,
                "messages": messages,
                "temperature": 0,
                "max_tokens": 1200,
                "response_format": {"type": "json_object"},
            },
            timeout=90,
        )
        if response.status_code >= 400:
            raise RuntimeError(f"OpenAI-compatible API error {response.status_code}: {response.text[:300]}")
        payload = response.json()
        choice = (payload.get("choices") or [{}])[0]
        content = ((choice.get("message") or {}).get("content") or "").strip()
        usage = payload.get("usage") or {}
        input_tokens = int(usage.get("prompt_tokens") or 0)
        output_tokens = int(usage.get("completion_tokens") or 0)
        return {
            "content": content,
            "usage": {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "total_tokens": int(usage.get("total_tokens") or input_tokens + output_tokens),
                "cost": _usage_cost(self.config.model_name, input_tokens, output_tokens),
                "raw": usage,
            },
        }

    def _sum_usage(self, rows: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
        input_tokens = sum(int(row.get("input_tokens") or 0) for row in rows)
        output_tokens = sum(int(row.get("output_tokens") or 0) for row in rows)
        return {
            "llm_input_tokens": input_tokens,
            "llm_output_tokens": output_tokens,
            "llm_total_tokens": sum(int(row.get("total_tokens") or 0) for row in rows) or input_tokens + output_tokens,
            "cost": round(sum(float(row.get("cost") or 0.0) for row in rows), 8),
            "sdk_duration_ms": 0,
            "sdk_num_turns": len(rows),
        }

    def _validation_error(self, ctx: CoreToolContext) -> str:
        if not ctx.last_success:
            return ""
        row_count = int(ctx.last_success.get("row_count") or 0)
        columns = [str(c) for c in ctx.last_success.get("columns") or []]
        required = [str(c) for c in ctx.required_columns or []]
        missing = [col for col in required if col not in columns]
        if missing:
            return (
                "The SQL executed, but the output columns do not match required_columns. "
                f"Missing required output columns: {missing}. Current columns: {columns}. "
                "Use SELECT expressions with AS aliases matching required_columns exactly."
            )
        if row_count == 0:
            return (
                "The SQL executed but returned zero rows. Reconsider datasource choice, join keys, "
                "filter values, and whether a UNION across similar tables is needed. "
                "Prefer joins/filters supported by sample_values."
            )
        return ""

    @staticmethod
    def _system_prompt(sql_dialect: str = "duckdb") -> str:
        dialect = (
            "PostgreSQL"
            if str(sql_dialect).strip().lower() == "postgres"
            else "DuckDB"
        )
        return (
            "You are the fast SQL generation stage of a data extraction system. "
            "Use only physical table and column names in the provided schema JSON. "
            "Never treat a required output alias as a physical column unless it is listed. "
            "For dirty names such as k0, col_12, field_7, or extra_9, infer bindings from "
            "dtype, sample values, and deterministic planning evidence. "
            "Prefer value-backed join evidence over natural-looking names. "
            f"Generate one read-only {dialect}-compatible SELECT or WITH query. "
            "The final SELECT must expose every required column using AS; quote aliases "
            "that are not simple SQL identifiers. "
            "Return JSON only with keys success, selected_tables, column_bindings, "
            "join_keys, sql, confidence, final_answer."
        )
