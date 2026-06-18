from __future__ import annotations

import re
from typing import Dict, Any

from langchain_core.messages import HumanMessage, SystemMessage

from tableagent.trajectory.collector import TrajectoryCollector
from tableagent.llm.text import extract_token_usage_from_response
from tableflows.extraction.sqlbot_core.cache import get_cached_sql
from tableflows.extraction.sqlbot_core.config import InternalPipelineConfig
from tableflows.extraction.sqlbot_core.error_utils import classify_error
from tableflows.extraction.sqlbot_core.planning import analyze_question
from tableflows.extraction.sqlbot_core.prompts import build_correction_prompt, build_system_prompt
from tableflows.extraction.sqlbot_core.state import InternalAgentState
from tableflows.extraction.sqlbot_core.tooling import build_export_payload, execute_sql_payload


def _extract_sql(text: str) -> str:
    raw = str(text or "").strip()
    fenced = re.search(r"```sql\s*(.*?)```", raw, flags=re.IGNORECASE | re.DOTALL)
    if fenced:
        return fenced.group(1).strip().rstrip(";")
    generic = re.search(r"```\s*(.*?)```", raw, flags=re.DOTALL)
    if generic:
        candidate = generic.group(1).strip()
        if candidate:
            return candidate.rstrip(";")
    select_match = re.search(r"(?is)\b(select|with)\b.+", raw)
    if select_match:
        return select_match.group(0).split("```")[0].strip().rstrip(";")
    return raw.rstrip(";")


def planning_node(state: InternalAgentState, config: InternalPipelineConfig) -> Dict[str, Any]:
    _ = config
    return {"analysis_plan": analyze_question(state)}


def generate_sql_node(state: InternalAgentState, config: InternalPipelineConfig) -> Dict[str, Any]:
    cache_key = state.get("cache_key")
    if cache_key:
        cached = get_cached_sql(cache_key)
        if cached:
            return {
                "candidate_sql": cached.sql,
                "last_sql": cached.sql,
            }

    if state.get("candidate_sql") and state.get("last_sql_error"):
        prompt = build_correction_prompt(
            error_type=state.get("error_type", "unknown") or "unknown",
            error_message=state.get("last_sql_error", ""),
            previous_sql=state.get("candidate_sql", ""),
            schema_context=state.get("schema_context", {}),
            analysis_plan=state.get("analysis_plan", {}),
        )
    else:
        prompt = (
            f"Schema:\n{state['schema_text']}\n\n"
            f"Question:\n{state['question']}\n\n"
            "请写出 SQL。"
        )

    system_prompt = build_system_prompt(
        schema_context=state.get("schema_context", {}),
        analysis_plan=state.get("analysis_plan", {}),
        retrieval_context=state.get("retrieval_context", {}),
        routing_decision=state.get("routing_decision", {}),
        output_mode=state["output_mode"],
        data_format=state["data_format"],
    )

    messages = [
        SystemMessage(content=system_prompt),
        HumanMessage(content=prompt),
    ]

    print(f"\n🤖 LLM 调用 (tableagent 集成)")
    print(f"   模型: {config.llm.model_name}")

    import time
    start_time = time.time()
    response = config.llm.invoke(messages)
    duration_ms = (time.time() - start_time) * 1000

    token_usage = extract_token_usage_from_response(response)

    print(f"✅ LLM 调用成功")
    if token_usage:
        print(f"   Token: prompt={token_usage['prompt']}, completion={token_usage['completion']}, total={token_usage['total']}")

    sql = _extract_sql(response.content)
    if not sql:
        return {
            "last_sql_error": "Empty SQL generated",
            "error_type": "empty_sql",
            "error_count": state.get("error_count", 0) + 1,
        }
    return {
        "candidate_sql": sql,
        "last_sql": sql,
        }


def validate_sql_node(state: InternalAgentState, config: InternalPipelineConfig) -> Dict[str, Any]:
    _ = config
    from tableflows.extraction.sqlbot_core.validation import validate_candidate_sql

    validation = validate_candidate_sql(state)
    if validation["valid"]:
        return {
            "validation_error": None,
            "error_type": None,
        }

    return {
        "validation_error": validation["error_message"],
        "last_sql_error": validation["error_message"],
        "error_type": validation["error_type"],
        "error_count": state.get("error_count", 0) + 1,
    }


def execute_sql_node(state: InternalAgentState, config: InternalPipelineConfig) -> Dict[str, Any]:
    _ = config
    sql = state.get("candidate_sql") or ""
    try:
        payload = execute_sql_payload(state["datasource_specs"], sql)
        result_df = payload["dataframe"]
        rows = payload["data"]
        if payload["row_count"] == 0 and not state.get("analysis_plan", {}).get("requires_aggregation", False):
            return {
                "sql_history": state.get("sql_history", []) + [
                    {
                        "sql": sql,
                        "success": False,
                        "error": "SQL returned empty result set",
                        "source": "sqlbot_core",
                    }
                ],
                "last_sql_error": "SQL returned empty result set",
                "error_type": "empty_result",
                "error_count": state.get("error_count", 0) + 1,
            }
        export_data = build_export_payload(result_df, state["output_mode"], state["data_format"])

        if state["output_mode"] == "qa":
            if len(result_df) == 1 and len(result_df.columns) == 1:
                final_answer = f"{result_df.columns[0]} = {result_df.iloc[0, 0]}"
            else:
                final_answer = f"Retrieved {len(result_df)} rows."
        else:
            final_answer = f"Retrieved {len(result_df)} rows."

        return {
            "sql_history": state.get("sql_history", []) + [
                {
                    "sql": sql,
                    "success": True,
                    "row_count": len(result_df),
                    "source": "sqlbot_core",
                }
            ],
            "query_result_data": {
                "data": rows,
                "columns": payload["columns"],
                "row_count": payload["row_count"],
            },
            "export_data": export_data,
            "final_answer": final_answer,
            "error": None,
            "last_sql_error": None,
        }
    except Exception as exc:
        return {
            "sql_history": state.get("sql_history", []) + [
                {
                    "sql": sql,
                    "success": False,
                    "error": str(exc),
                    "source": "sqlbot_core",
                }
            ],
            "last_sql_error": str(exc),
            "error_type": classify_error(str(exc))["error_type"],
            "error_count": state.get("error_count", 0) + 1,
        }


def should_retry(state: InternalAgentState) -> str:
    if state.get("query_result_data") is not None or state.get("export_data") is not None:
        return "finish"
    if state.get("error_count", 0) <= state.get("max_retries", 1):
        return "retry"
    return "error"


def should_execute(state: InternalAgentState) -> str:
    if state.get("validation_error"):
        return "retry"
    return "execute"
