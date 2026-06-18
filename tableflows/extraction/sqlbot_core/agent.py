from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence

from langchain_openai import ChatOpenAI

from tableflows.extraction.utils.native_engine import run_native_extraction
from tableflows.extraction.sqlbot_core.cache import build_cache_key, put_cached_sql
from tableflows.extraction.sqlbot_core.config import InternalPipelineConfig
from tableflows.extraction.sqlbot_core.graph import build_graph
from tableflows.extraction.sqlbot_core.schema import build_schema_context
from tableflows.extraction.sqlbot_core.state import DataFormat, InternalAgentState, OutputMode


@dataclass
class InternalSQLBotAgent:
    model: str
    api_base: str
    api_key: str
    timeout_seconds: float = 20.0
    verbose: bool = False

    def _create_llm(self) -> ChatOpenAI:
        return ChatOpenAI(
            model_name=self.model,
            openai_api_base=self.api_base,
            openai_api_key=self.api_key,
            temperature=0.0,
            timeout=self.timeout_seconds,
            max_retries=0,
        )

    async def run(
        self,
        *,
        question: str,
        datasource_specs: Sequence[Dict[str, Any]],
        output_mode: str = OutputMode.QA.value,
        data_format: str = DataFormat.JSON.value,
        max_retries: int = 2,
    ) -> Dict[str, Any]:
        schema_context = build_schema_context(datasource_specs)
        schema_text = schema_context["schema_text"]
        cache_key = build_cache_key(
            question=question,
            schema_text=schema_text,
            output_mode=output_mode,
            data_format=data_format,
        )
        config = InternalPipelineConfig(
            llm=self._create_llm(),
            verbose=self.verbose,
        )
        runnable = build_graph(config)
        initial_state: InternalAgentState = {
            "question": question,
            "datasource_specs": list(datasource_specs),
            "schema_text": schema_text,
            "schema_context": schema_context,
            "analysis_plan": {},
            "output_mode": output_mode,
            "data_format": data_format,
            "cache_key": cache_key,
            "routing_decision": {},
            "retrieval_context": {},
            "sql_history": [],
            "candidate_sql": None,
            "last_sql": None,
            "last_sql_error": None,
            "error_count": 0,
            "max_retries": max_retries,
            "error": None,
            "error_type": None,
            "validation_error": None,
            "query_result_data": None,
            "export_data": None,
            "final_answer": None,
        }

        try:
            final_state = await runnable.ainvoke(initial_state)
        except Exception as exc:
            import traceback
            print(f"❌ LangGraph 执行失败: {exc}")
            print(traceback.format_exc())
            fallback = run_native_extraction(
                question=question,
                datasource_specs=datasource_specs,
                output_mode=output_mode,
                data_format=data_format,
            )
            fallback["sql_history"][0]["source"] = "sqlbot_core_fallback_native"
            fallback["error"] = str(exc)
            return fallback

        if final_state.get("query_result_data") is not None or final_state.get("export_data") is not None:
            if final_state.get("last_sql"):
                put_cached_sql(cache_key, final_state["last_sql"], source="sqlbot_core")
            return {
                "success": True,
                "final_answer": final_state.get("final_answer", "") or "",
                "last_sql": final_state.get("last_sql", "") or "",
                "sql_history": final_state.get("sql_history", []) or [],
                "query_result_data": final_state.get("query_result_data"),
                "export_data": final_state.get("export_data"),
                "error": final_state.get("error", "") or final_state.get("last_sql_error", "") or "",
            }

        fallback = run_native_extraction(
            question=question,
            datasource_specs=datasource_specs,
            output_mode=output_mode,
            data_format=data_format,
        )
        fallback["sql_history"][0]["source"] = "sqlbot_core_empty_fallback_native"
        fallback["error"] = final_state.get("last_sql_error", "") or ""
        if fallback.get("last_sql"):
            put_cached_sql(cache_key, fallback["last_sql"], source="sqlbot_core_fallback")
        return fallback
