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
from ..tools.sql_tools import SQLToolContext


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
        datasource_specs: Sequence[Dict[str, Any]],
        required_columns: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        ctx = SQLToolContext(
            question=question,
            datasource_specs=datasource_specs,
            required_columns=list(required_columns or []),
        )
        usage_history: List[Dict[str, Any]] = []
        messages = [
            {"role": "system", "content": self._system_prompt()},
            {
                "role": "user",
                "content": (
                    "Question:\n"
                    f"{question}\n\n"
                    "Schema context JSON:\n"
                    f"{json.dumps(ctx.schema, ensure_ascii=False, default=str)}\n\n"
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
            sql = str(final_payload.get("sql") or "").strip()
            if not sql:
                messages.append({"role": "assistant", "content": text})
                messages.append(
                    {
                        "role": "user",
                        "content": "No SQL was returned. Return JSON with a non-empty sql field.",
                    }
                )
                continue

            result = ctx.execute_tool_result({"sql": sql})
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
                "sql_history": list(ctx.sql_history),
                "llm_usage_history": usage_history,
                **usage_total,
            }
        return {
            "success": False,
            "final_answer": str(final_payload.get("final_answer") or ""),
            "last_sql": ctx.last_sql,
            "query_result_data": None,
            "error": ctx.last_error or "No successful SQL execution.",
            "sql_history": list(ctx.sql_history),
            "llm_usage_history": usage_history,
            **usage_total,
        }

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

    def _validation_error(self, ctx: SQLToolContext) -> str:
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
    def _system_prompt() -> str:
        return (
            "You are a SQL extraction agent. Use only the provided schema JSON. "
            "Never invent table or column names. Generate read-only SELECT or WITH SQL. "
            "If required_columns are provided, final result must include those columns. "
            "Return JSON only with keys success, sql, final_answer."
        )
