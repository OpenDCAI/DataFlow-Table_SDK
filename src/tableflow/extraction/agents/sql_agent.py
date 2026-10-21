"""Claude SDK SQL extraction agent."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from tableflow.core.config import claude_sdk_env

from ..config import ExtractionConfig
from ..tools.core_tools import CoreToolContext, build_core_mcp_server


SQL_RESULT_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "success": {"type": "boolean"},
        "sql": {"type": "string"},
        "final_answer": {"type": "string"},
    },
    "required": ["success", "sql", "final_answer"],
    "additionalProperties": False,
}


def _load_sdk_symbols() -> Dict[str, Any]:
    try:
        from claude_agent_sdk import ClaudeAgentOptions, query
    except ImportError as exc:  # pragma: no cover - env dependent
        raise RuntimeError(
            "Claude extraction requires claude-agent-sdk. Install the SDK before running."
        ) from exc
    return {"ClaudeAgentOptions": ClaudeAgentOptions, "query": query}


def _message_usage(message: Any) -> Dict[str, Any]:
    usage = getattr(message, "usage", None)
    if not isinstance(usage, dict) or not usage:
        return {}

    cache_tokens = int(usage.get("cache_creation_input_tokens") or 0) + int(
        usage.get("cache_read_input_tokens") or 0
    )
    input_tokens = int(usage.get("input_tokens") or usage.get("prompt_tokens") or cache_tokens or 0)
    output_tokens = int(usage.get("output_tokens") or usage.get("completion_tokens") or 0)
    total_tokens = int(usage.get("total_tokens") or input_tokens + output_tokens)
    payload: Dict[str, Any] = {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": total_tokens,
        "raw": usage,
    }
    for attr in ("total_cost_usd", "duration_ms", "num_turns"):
        value = getattr(message, attr, None)
        if value is not None:
            payload[attr] = value
    return payload


def _structured_output(message: Any) -> Dict[str, Any]:
    content = getattr(message, "content", None)
    if not isinstance(content, list):
        return {}
    for block in content:
        if getattr(block, "name", None) == "StructuredOutput":
            payload = getattr(block, "input", None)
            if isinstance(payload, dict):
                return payload
    return {}


def _result_payload(message: Any) -> Dict[str, Any]:
    payload = _structured_output(message)
    if payload:
        return payload
    result = getattr(message, "result", None)
    if isinstance(result, dict):
        return result
    if isinstance(result, str) and result.strip():
        try:
            parsed = json.loads(result)
        except Exception:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _sum_usage(rows: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    # The SDK ResultMessage reports cumulative usage for the whole query.
    # Summing it with per-turn AssistantMessage usage double-counts tokens.
    cumulative_rows = [row for row in rows if "num_turns" in row]
    if cumulative_rows:
        row = cumulative_rows[-1]
        input_tokens = int(row.get("input_tokens") or 0)
        output_tokens = int(row.get("output_tokens") or 0)
        return {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": int(
                row.get("total_tokens") or input_tokens + output_tokens
            ),
            "cost": round(float(row.get("total_cost_usd") or 0.0), 8),
            "duration_ms": int(row.get("duration_ms") or 0),
            "num_turns": int(row.get("num_turns") or 0),
        }

    total = {
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "cost": 0.0,
        "duration_ms": 0,
        "num_turns": 0,
    }
    for row in rows:
        total["input_tokens"] += int(row.get("input_tokens") or 0)
        total["output_tokens"] += int(row.get("output_tokens") or 0)
        total["total_tokens"] += int(row.get("total_tokens") or 0)
        total["cost"] += float(row.get("total_cost_usd") or 0.0)
        total["duration_ms"] += int(row.get("duration_ms") or 0)
        total["num_turns"] += int(row.get("num_turns") or 0)
    if not total["total_tokens"]:
        total["total_tokens"] = total["input_tokens"] + total["output_tokens"]
    total["cost"] = round(float(total["cost"]), 8)
    return total


def _gpt41_cost(input_tokens: int, output_tokens: int) -> float:
    return round(input_tokens * 2.0 / 1_000_000 + output_tokens * 8.0 / 1_000_000, 8)


def _cost_for_model(
    model_name: Optional[str],
    input_tokens: int,
    output_tokens: int,
    reported_cost: float,
) -> float:
    normalized = str(model_name or "").strip().lower()
    if normalized.startswith("glm-4-flash"):
        return 0.0
    if normalized.startswith("gpt-4.1"):
        return _gpt41_cost(input_tokens, output_tokens)
    return round(float(reported_cost or 0.0), 8)


@dataclass
class ClaudeSQLAgent:
    config: ExtractionConfig

    async def run(
        self,
        *,
        question: str,
        datasource_specs: Sequence[Dict[str, Any]],
        required_columns: Optional[Sequence[str]] = None,
        semantic_context: str = "",
        level: str = "",
        repair_context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        ctx = CoreToolContext(
            question=question,
            datasource_specs=datasource_specs,
            required_columns=list(required_columns or []),
            semantic_context=str(semantic_context or ""),
            preview_rows=self.config.preview_rows,
            sample_values=self.config.sample_values,
            semantic_judge_mode=self.config.semantic_judge_mode,
            semantic_judge_api_base=self.config.semantic_judge_api_base,
            semantic_judge_api_key=self.config.semantic_judge_api_key,
            semantic_judge_model=self.config.semantic_judge_model,
            vision_model=self.config.vision_model,
            semantic_contract_mode=self.config.semantic_contract_mode,
        )
        planning_evidence = self._planning_evidence(ctx)
        sdk = _load_sdk_symbols()
        options = sdk["ClaudeAgentOptions"](
            **self._options(
                ctx,
                level=level,
                repair_mode=repair_context is not None,
            )
        )
        final_payload: Dict[str, Any] = {}
        usage_history: List[Dict[str, Any]] = []
        error = ""

        try:
            async for message in sdk["query"](
                prompt=self._prompt(
                    question,
                    ctx,
                    repair_context=repair_context,
                    planning_evidence=planning_evidence,
                ),
                options=options,
            ):
                usage = _message_usage(message)
                if usage:
                    usage_history.append(usage)
                payload = _result_payload(message)
                if payload:
                    final_payload = payload
        except Exception as exc:
            error = str(exc)

        usage_total = _sum_usage(usage_history)
        usage_total["cost"] = _cost_for_model(
            self.config.cost_model_name,
            int(usage_total.get("input_tokens") or 0),
            int(usage_total.get("output_tokens") or 0),
            float(usage_total.get("cost") or 0.0),
        )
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
                # Present only for image-table extraction: the neutral grid with
                # merge spans, so downstream can render Excel with real merged
                # cells instead of a flattened CSV.
                "structured_table": ctx.last_structured_table,
                "error": "",
                "sql_history": list(ctx.sql_history),
                "tool_call_history": list(ctx.tool_call_history),
                "semantic_judge_history": list(ctx.semantic_judge_history),
                "resolved_tool_policy": ctx.resolved_tool_policy,
                "llm_usage_history": usage_history,
                **self._usage_fields(usage_total),
            }

        return {
            "success": False,
            "final_answer": str(final_payload.get("final_answer") or ""),
            "last_sql": ctx.last_sql,
            "query_result_data": None,
            "error": ctx.last_error or error or "No successful SQL execution.",
            "sql_history": list(ctx.sql_history),
            "tool_call_history": list(ctx.tool_call_history),
            "semantic_judge_history": list(ctx.semantic_judge_history),
            "resolved_tool_policy": ctx.resolved_tool_policy,
            "llm_usage_history": usage_history,
            **self._usage_fields(usage_total),
        }

    def _options(
        self,
        ctx: CoreToolContext,
        *,
        level: str = "",
        repair_mode: bool = False,
    ) -> Dict[str, Any]:
        resolved_policy = (
            "repair_specialist"
            if repair_mode
            else self._resolve_tool_policy(ctx, level=level)
        )
        ctx.resolved_tool_policy = resolved_policy
        allowed_tools = self._allowed_tools(
            policy=resolved_policy,
            schema_complexity=self._schema_complexity(ctx),
        )
        has_image = any(
            str(spec.get("type") or "").lower() == "image"
            for spec in ctx.datasource_specs
        )
        if not has_image:
            allowed_tools = [
                name for name in allowed_tools
                if name not in {
                    "mcp__table_sql__describe_image",
                    "mcp__table_sql__extract_image_table",
                    "mcp__table_sql__image_metadata",
                }
            ]
        max_turns = self.config.max_turns
        if resolved_policy == "latency_fast" and not has_image:
            max_turns = 1
        elif resolved_policy == "capability_aggregated":
            max_turns = min(max_turns, 4)
        elif resolved_policy == "repair_specialist":
            max_turns = min(max_turns, 3)
        opts: Dict[str, Any] = {
            "system_prompt": self._system_prompt(),
            "model": self._resolve_sdk_model(),
            "mcp_servers": {"table_sql": build_core_mcp_server(ctx, set(allowed_tools))},
            "allowed_tools": allowed_tools,
            "permission_mode": self.config.permission_mode,
            # The runtime captures execute_sql output directly. A clean-schema
            # fast path does not need a second model turn just to summarize it.
            "max_turns": max_turns,
            "env": self._env(),
            "setting_sources": [],
            "skills": [],
        }
        if resolved_policy == "capability_aggregated":
            opts["tools"] = allowed_tools
        if self.config.structured_output:
            opts["output_format"] = {"type": "json_schema", "schema": SQL_RESULT_SCHEMA}
        if self.config.settings_path:
            path = Path(self.config.settings_path)
            if path.exists():
                opts["settings"] = str(path)
        return opts

    @staticmethod
    def _planning_evidence(ctx: CoreToolContext) -> Dict[str, Any]:
        """Provide the same deterministic evidence an agent could request.

        The evidence is derived solely from the question, exposed schema and
        sampled data. Injecting it prevents a capable agent from silently
        skipping its own discovery tools on a first successful SQL execution.
        """

        payload = ctx.prepare_query_context(["intent", "semantics", "datasources"])
        evidence = payload.get("evidence") or {}
        semantics = evidence.get("semantics") or {}
        datasources = evidence.get("datasources") or {}
        datasource_set = datasources.get("datasource_set_evidence") or {}
        return {
            "recommended_plan": payload.get("recommended_plan_evidence") or {},
            "intent": evidence.get("intent") or {},
            "column_candidates": list(semantics.get("column_candidates") or [])[:12],
            "predicate_candidates": list(semantics.get("predicate_candidates") or [])[:10],
            "selected_datasource_set": list(
                datasource_set.get("selected_datasource_set") or []
            )[:5],
            "join_candidates": list(datasource_set.get("join_candidates") or [])[:10],
            "join_hints": list(datasources.get("join_hints") or [])[:12],
            "evidence_is_advisory": True,
            "fairness_note": (
                "This evidence is computed only from the question, exposed schema, "
                "and sampled datasource values; it contains no answer key or benchmark metadata."
            ),
        }

    def _resolve_tool_policy(self, ctx: CoreToolContext, *, level: str = "") -> str:
        datasource_specs = (
            getattr(ctx, "datasource_specs", None) or []
        )
        image_count = sum(
            str(spec.get("type") or "").strip().lower() == "image"
            for spec in datasource_specs
        )
        if image_count:
            return (
                "image_extraction"
                if image_count == len(datasource_specs)
                else "multimodal_extraction"
            )
        policy = (self.config.tool_policy or "latency_adaptive").strip().lower()
        if policy != "latency_adaptive":
            return policy

        return (
            "latency_fast"
            if self._schema_complexity(ctx) == "simple"
            else "baseline"
        )

    @staticmethod
    def _schema_complexity(ctx: CoreToolContext) -> str:
        tables = list(ctx.schema_context.get("tables", []) or [])
        if any(table.get("error") for table in tables if isinstance(table, dict)):
            return "crowded"
        if len(tables) > 3:
            return "crowded"
        if any(table.get("semantic_column_hints") for table in tables if isinstance(table, dict)):
            return "ambiguous"

        physical_columns = [
            str(column.get("name") or "")
            for table in tables
            if isinstance(table, dict)
            for column in (table.get("columns") or [])
            if isinstance(column, dict)
        ]
        dirty_columns = [
            name
            for name in physical_columns
            if re.fullmatch(r"(?:k\d+|c\d+|col(?:umn)?[_-]?\d+|field[_-]?\d+)", name, re.I)
        ]
        if len(dirty_columns) >= 2 and len(dirty_columns) * 4 >= max(1, len(physical_columns)):
            return "ambiguous"

        return "simple"

    def _allowed_tools(
        self,
        *,
        policy: Optional[str] = None,
        schema_complexity: str = "ambiguous",
    ) -> List[str]:
        policy = (policy or self.config.tool_policy or "combined").strip().lower()
        base = [
            "mcp__table_sql__validate_sql",
            "mcp__table_sql__execute_sql",
        ]
        optional = {
            "schema": "mcp__table_sql__get_schema_context",
            "semantic": "mcp__table_sql__infer_column_semantics",
            "query_semantics": "mcp__table_sql__infer_query_semantics",
            "query_plan_hints": "mcp__table_sql__infer_query_plan_hints",
            "query_context": "mcp__table_sql__prepare_query_context",
            "ranker": "mcp__table_sql__rank_datasources",
            "datasource_set": "mcp__table_sql__plan_datasource_set",
            "join": "mcp__table_sql__suggest_join_hints",
            "plancheck": "mcp__table_sql__validate_query_plan",
            "diagnosis": "mcp__table_sql__diagnose_sql_result",
            "analysis": "mcp__table_sql__analyze_question",
        }
        image_tools = [
            "mcp__table_sql__describe_image",
            "mcp__table_sql__extract_image_table",
            "mcp__table_sql__image_metadata",
        ]
        if policy == "image_extraction":
            tools = list(image_tools) if self.config.enable_image_tools else []
        elif policy == "multimodal_extraction":
            tools = [
                optional["schema"],
                "mcp__table_sql__execute_sql",
                *(
                    image_tools
                    if self.config.enable_image_tools
                    else []
                ),
            ]
        elif policy == "latency_fast":
            tools = ["mcp__table_sql__execute_sql"]
        elif policy == "repair_specialist":
            tools = [
                optional["plancheck"],
                "mcp__table_sql__execute_sql",
            ]
        elif policy == "capability_aggregated":
            tools = [optional["query_context"], "mcp__table_sql__execute_sql"]
        elif policy == "baseline":
            tools = [
                optional["analysis"],
                optional["schema"],
                optional["ranker"],
                optional["join"],
                *base,
                optional["diagnosis"],
            ]
        elif policy == "semantic":
            tools = [*base, optional["semantic"], optional["query_semantics"]]
        elif policy == "predicate":
            tools = [*base, optional["query_semantics"]]
        elif policy == "ranker":
            tools = [*base, optional["query_semantics"], optional["ranker"], optional["join"]]
        elif policy == "coverage":
            tools = [*base, optional["query_semantics"], optional["ranker"], optional["join"]]
        elif policy == "diagnosis":
            tools = [*base, optional["diagnosis"]]
        elif policy == "plancheck_only":
            tools = [optional["plancheck"], "mcp__table_sql__execute_sql", optional["diagnosis"]]
        elif policy == "plancheck_semantic":
            tools = [
                optional["query_plan_hints"],
                optional["plancheck"],
                "mcp__table_sql__execute_sql",
                optional["diagnosis"],
            ]
        elif policy == "plancheck_l3_setplanner":
            tools = [
                optional["query_plan_hints"],
                optional["datasource_set"],
                optional["plancheck"],
                "mcp__table_sql__execute_sql",
                optional["diagnosis"],
            ]
        elif policy in {"plancheck", "plancheck_fastpath"}:
            if policy == "plancheck_fastpath" and schema_complexity == "simple":
                tools = ["mcp__table_sql__execute_sql"]
            elif schema_complexity == "simple":
                tools = [optional["plancheck"], "mcp__table_sql__execute_sql"]
            elif schema_complexity == "ambiguous":
                tools = [optional["query_plan_hints"], optional["plancheck"], "mcp__table_sql__execute_sql", optional["diagnosis"]]
            else:
                tools = [
                    optional["query_plan_hints"],
                    optional["datasource_set"],
                    optional["plancheck"],
                    "mcp__table_sql__execute_sql",
                    optional["diagnosis"],
                ]
        elif policy == "all":
            tools = list(self.config.allowed_tools)
        else:
            if schema_complexity == "simple":
                tools = list(base)
            elif schema_complexity == "ambiguous":
                tools = [*base, optional["semantic"], optional["query_semantics"], optional["diagnosis"]]
            else:
                tools = [
                    *base,
                    optional["semantic"],
                    optional["query_semantics"],
                    optional["ranker"],
                    optional["join"],
                    optional["diagnosis"],
                ]
        if (
            policy != "image_extraction"
            and "mcp__table_sql__execute_sql" not in tools
        ):
            tools.append("mcp__table_sql__execute_sql")
        if self.config.enable_image_tools:
            for image_tool in image_tools:
                if image_tool not in tools:
                    tools.append(image_tool)
        if self.config.structured_output and "StructuredOutput" not in tools:
            tools.append("StructuredOutput")
        if not self.config.structured_output:
            tools = [tool_name for tool_name in tools if tool_name != "StructuredOutput"]
        return tools

    def _env(self) -> Dict[str, str]:
        env = claude_sdk_env(self.config.extra_env or {})
        for src, dst in (
            ("TABLEFLOW_CLAUDE_ANTHROPIC_BASE_URL", "ANTHROPIC_BASE_URL"),
            ("ANTHROPIC_BASE_URL", "ANTHROPIC_BASE_URL"),
            ("TABLEFLOW_CLAUDE_AUTH_TOKEN", "ANTHROPIC_AUTH_TOKEN"),
            ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_AUTH_TOKEN"),
            ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"),
        ):
            value = os.getenv(src, "").strip()
            if value and dst not in env:
                env[dst] = value
        settings = self._load_settings()
        if "ANTHROPIC_BASE_URL" not in env:
            base_url = str(settings.get("anthropicBaseURL", "") or "").strip()
            if base_url:
                env["ANTHROPIC_BASE_URL"] = base_url
        if "ANTHROPIC_AUTH_TOKEN" not in env:
            token = str(settings.get("anthropicAuthToken", "") or "").strip()
            if not token:
                token = self._api_key_from_model_override(settings)
            if token:
                env["ANTHROPIC_AUTH_TOKEN"] = token
                env.setdefault("ANTHROPIC_API_KEY", token)
        return env

    def _resolve_sdk_model(self) -> str:
        if self.config.model_name and self.config.model_name.startswith("claude-"):
            return self.config.model_name
        override_key = self._default_model_from_settings()
        return override_key or self.config.model_name

    def _load_settings(self) -> Dict[str, Any]:
        if not self.config.settings_path:
            return {}
        try:
            with open(self.config.settings_path, "r", encoding="utf-8") as f:
                payload = json.load(f)
        except Exception:
            return {}
        return payload if isinstance(payload, dict) else {}

    def _default_model_from_settings(self) -> str:
        overrides = self._load_settings().get("modelOverrides") or {}
        if not isinstance(overrides, dict):
            return ""
        for model_name in overrides:
            if str(model_name).startswith("claude-"):
                return str(model_name)
        return ""

    @staticmethod
    def _api_key_from_model_override(settings: Dict[str, Any]) -> str:
        overrides = settings.get("modelOverrides") or {}
        if not isinstance(overrides, dict):
            return ""
        for override in overrides.values():
            if isinstance(override, dict) and override.get("apiKey"):
                return str(override["apiKey"])
        return ""

    @staticmethod
    def _usage_fields(usage: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "llm_input_tokens": int(usage.get("input_tokens") or 0),
            "llm_output_tokens": int(usage.get("output_tokens") or 0),
            "llm_total_tokens": int(usage.get("total_tokens") or 0),
            "cost": float(usage.get("cost") or 0.0),
            "sdk_duration_ms": int(usage.get("duration_ms") or 0),
            "sdk_num_turns": int(usage.get("num_turns") or 0),
        }

    @staticmethod
    def _system_prompt() -> str:
        from ..core.query_contract import SQL_GENERATION_GUIDANCE
        return (
            SQL_GENERATION_GUIDANCE + " "
            "You are a SQL extraction agent. "
            "You are the Claude SDK upgrade of the legacy SQLBot core pipeline: "
            "use the available core tools as capabilities, but decide the order yourself. "
            "The user prompt includes a compact schema for this task. "
            "Use only listed tables and columns. Never invent column names. "
            "Before writing SQL, verify that required output columns can be supported by physical columns; "
            "call infer_column_semantics when available, especially for dirty or ambiguous columns. "
            "For filters, comparisons, ordering, aggregation, or distinct requirements, call infer_query_semantics "
            "when available and verify predicate columns before writing WHERE, GROUP BY, ORDER BY, or LIMIT clauses. "
            "Use high-confidence semantic candidates directly; treat high-risk candidates only as hypotheses. "
            "For multi-datasource tasks, call rank_datasources and suggest_join_hints when available. "
            "If validate_query_plan is available, draft SQL and call it before execute_sql; "
            "do not execute high-risk plans. If risk_level is high, make at most one targeted plan repair "
            "using blocking_issues and suggested_fix. "
            "If infer_query_plan_hints is available, use it as the compact source of output, predicate, "
            "and datasource-set evidence. "
            "If prepare_query_context is available, call it only when the inline schema is insufficient. "
            "It returns compact intent, semantic, datasource-ranking, set-coverage, and join evidence in one call. "
            "For clear schemas, execute SQL directly without calling it. "
            "The context tool returns evidence, not a final SQL plan; you remain responsible for the SQL. "
            "For multi-datasource queries, treat datasource_set_evidence.selected_datasource_set as the recommended "
            "minimal connected set. Prefer join candidates supported by value_overlap or normalized_key_overlap; "
            "a natural-looking column name alone is weak evidence when its sample values do not join. "
            "You may call validate_sql, execute_sql, and diagnose_sql_result when useful. "
            "In dirty schemas, do not replace k*/col_*/field_* physical columns or key-pattern joins "
            "with natural-looking names unless validate_query_plan reports low or medium risk. "
            "If semantic_column_hints appear, treat them as assisted-ablation metadata and use the "
            "hint column as the physical SQL column. "
            "Generate one read-only SELECT or WITH SQL, then call execute_sql. "
            "Final SELECT aliases must exactly include any required output columns. "
            "If execute_sql returns an error, make at most one targeted repair using the structured error_type. "
            "If execute_sql returns zero rows, call diagnose_sql_result when available, then make at most one justified repair. "
            "Repairs must be based on tool errors or diagnosis; do not blindly rewrite SQL. "
            "The result data is collected by the runtime, so do not paste table rows in final_answer. "
            "When image datasources are present (type=image), they cannot be queried with SQL. "
            "Call extract_image_table on the image path to convert a tabular image into a markdown table, "
            "then use that extracted data to answer the question. Call describe_image for chart/figure images "
            "when you need a content summary. Do not attempt to write SQL against image datasources."
        )

    def _prompt(
        self,
        question: str,
        ctx: Optional[CoreToolContext] = None,
        *,
        repair_context: Optional[Dict[str, Any]] = None,
        planning_evidence: Optional[Dict[str, Any]] = None,
    ) -> str:
        image_count = sum(
            str(spec.get("type") or "").strip().lower() == "image"
            for spec in (ctx.datasource_specs if ctx else [])
        )
        if image_count and ctx and image_count == len(ctx.datasource_specs):
            task_instruction = (
                "Use only the image tools. For a table or form image, call "
                "extract_image_table. For a chart or figure, call describe_image. "
                "Do not generate SQL for image datasources."
            )
        elif image_count:
            task_instruction = (
                "Use image tools for image datasources and execute_sql only for "
                "tabular datasources. Do not reference image paths as SQL tables."
            )
        else:
            task_instruction = (
                "Return the requested table/data by executing SQL with the "
                "available tools."
            )
        parts = [
            f"Question:\n{question}",
            task_instruction,
        ]
        if repair_context:
            parts.append(
                "Repair context from a rejected fast attempt:\n"
                + json.dumps(
                    repair_context,
                    ensure_ascii=False,
                    default=str,
                    separators=(",", ":"),
                )
            )
            parts.append(
                "This is a targeted repair. You are the repair critic, not the original query "
                "generator. Identify the failed "
                "assumption in the rejected attempt (physical column binding, datasource choice, "
                "join path, predicate grounding, aggregation grain, or output contract). Change "
                "that assumption explicitly instead of repeating broad schema discovery. Validate "
                "the revised plan once, then execute the repaired SQL. Do not repeat the rejected "
                "SQL unless the only issue is an output alias."
            )
        if self.config.inline_schema and ctx is not None:
            parts.append(f"Compact schema JSON:\n{ctx.inline_schema_text()}")
        if planning_evidence:
            parts.append(
                "Deterministic planning evidence (advisory, computed from the exposed data):\n"
                + json.dumps(planning_evidence, ensure_ascii=False, default=str)
            )
        return "\n\n".join(parts)
