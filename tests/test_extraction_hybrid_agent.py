import asyncio

from tableflow.extraction.agents.hybrid_sql_agent import HybridSQLAgent
from tableflow.extraction.agents.sql_agent import (
    ClaudeSQLAgent,
    _cost_for_model,
    _sum_usage,
)
from tableflow.extraction.bench.run_hdrbench import _report
from tableflow.extraction.config import ExtractionConfig


def _result(
    *,
    success=True,
    sql="SELECT name FROM scores",
    columns=None,
    rows=None,
    error="",
    input_tokens=10,
    output_tokens=2,
    cost=0.001,
):
    columns = ["name"] if columns is None else columns
    rows = [{"name": "alice"}] if rows is None else rows
    query_result_data = (
        {
            "data": rows,
            "columns": columns,
            "row_count": len(rows),
        }
        if success
        else None
    )
    return {
        "success": success,
        "last_sql": sql,
        "query_result_data": query_result_data,
        "error": error,
        "sql_history": [{"success": success, "sql": sql}],
        "llm_usage_history": [
            {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "total_tokens": input_tokens + output_tokens,
            }
        ],
        "tool_call_history": [],
        "semantic_judge_history": [],
        "llm_input_tokens": input_tokens,
        "llm_output_tokens": output_tokens,
        "llm_total_tokens": input_tokens + output_tokens,
        "cost": cost,
        "sdk_num_turns": 1,
        "resolved_tool_policy": "baseline",
    }


class _FastAgent:
    def __init__(self, result):
        self.result = result
        self.calls = 0

    def run(self, **kwargs):
        self.calls += 1
        self.kwargs = kwargs
        return self.result


class _RepairAgent:
    def __init__(self, result):
        self.result = result
        self.calls = 0

    async def run(self, **kwargs):
        self.calls += 1
        self.kwargs = kwargs
        return self.result


def _agent(fast_result, repair_result=None):
    fast = _FastAgent(fast_result)
    repair = _RepairAgent(repair_result or _result())
    agent = HybridSQLAgent(
        ExtractionConfig(),
        fast_agent=fast,
        repair_agent=repair,
    )
    return agent, fast, repair


def test_hybrid_returns_accepted_fast_result_without_sdk_repair():
    agent, fast, repair = _agent(_result())

    result = asyncio.run(
        agent.run(
            question="List names.",
            datasource_specs=[],
            required_columns=["name"],
            level="l0",
        )
    )

    assert result["success"] is True
    assert result["hybrid_metrics"]["selected_phase"] == "fast"
    assert result["hybrid_metrics"]["escalated"] is False
    assert result["resolved_tool_policy"] == "hybrid_fast"
    assert fast.calls == 1
    assert repair.calls == 0


def test_hybrid_escalates_failed_fast_sql_and_combines_usage():
    fast_result = _result(
        success=False,
        sql="SELECT missing FROM scores",
        error="missing column",
        input_tokens=11,
        output_tokens=3,
        cost=0.01,
    )
    repair_result = _result(
        sql="SELECT name FROM scores",
        input_tokens=20,
        output_tokens=4,
        cost=0.02,
    )
    agent, _, repair = _agent(fast_result, repair_result)

    result = asyncio.run(
        agent.run(
            question="List names.",
            datasource_specs=[],
            required_columns=["name"],
            level="l1",
        )
    )

    assert result["success"] is True
    assert result["hybrid_metrics"]["selected_phase"] == "repair"
    assert result["hybrid_metrics"]["escalated"] is True
    assert result["llm_input_tokens"] == 31
    assert result["llm_output_tokens"] == 7
    assert result["cost"] == 0.03
    assert [row["hybrid_phase"] for row in result["sql_history"]] == [
        "fast",
        "repair",
    ]
    assert repair.kwargs["repair_context"]["previous_sql"] == (
        "SELECT missing FROM scores"
    )
    assert "fast_execution_failed" in repair.kwargs["repair_context"]["reasons"]


def test_hybrid_escalates_nonempty_result_missing_required_columns():
    fast_result = _result(columns=["score"], rows=[{"score": 7}])
    agent, _, repair = _agent(fast_result)

    result = asyncio.run(
        agent.run(
            question="List names.",
            datasource_specs=[],
            required_columns=["name"],
        )
    )

    assert result["hybrid_metrics"]["escalated"] is True
    assert result["hybrid_metrics"]["selected_phase"] == "repair"
    assert repair.kwargs["repair_context"]["result_columns"] == ["score"]
    assert result["hybrid_metrics"]["escalation_reasons"] == [
        "missing_required_columns:name"
    ]


def test_hybrid_does_not_report_success_when_repair_contract_is_rejected():
    fast_result = _result(success=False, error="syntax error")
    repair_result = _result(columns=["score"], rows=[{"score": 7}])
    agent, _, _ = _agent(fast_result, repair_result)

    result = asyncio.run(
        agent.run(
            question="List names.",
            datasource_specs=[],
            required_columns=["name"],
        )
    )

    assert result["success"] is False
    assert result["hybrid_metrics"]["selected_phase"] == "none"
    assert result["hybrid_metrics"]["repair_rejection_reasons"] == [
        "missing_required_columns:name"
    ]
    assert "hybrid repair rejected" in result["error"].lower()


def test_claude_repair_prompt_includes_fast_failure_context():
    agent = ClaudeSQLAgent(ExtractionConfig(inline_schema=False))

    prompt = agent._prompt(
        "List names.",
        repair_context={
            "previous_sql": "SELECT missing FROM scores",
            "execution_error": "missing column",
        },
    )

    assert "Repair context from a rejected fast attempt" in prompt
    assert "SELECT missing FROM scores" in prompt
    assert "targeted repair" in prompt


def test_hybrid_report_summarizes_escalation_and_latency():
    rows = [
        {
            "backend": "hybrid",
            "level": "l0",
            "success": True,
            "result_match": True,
            "match_detail": "exact_match",
            "execution_time": 2.0,
            "attempts": 1,
            "llm_total_tokens": 12,
            "llm_input_tokens": 10,
            "llm_output_tokens": 2,
            "accounting_input_tokens": 8,
            "accounting_output_tokens": 1,
            "accounting_total_tokens": 9,
            "model_request_count": 1,
            "sdk_num_turns": 0,
            "http_error_count": 0,
            "cost": 0.01,
            "hybrid_escalated": False,
            "hybrid_selected_phase": "fast",
            "hybrid_fast_duration_ms": 1900,
            "hybrid_repair_duration_ms": 0,
            "hybrid_fast_input_tokens": 10,
            "hybrid_repair_input_tokens": 0,
            "hybrid_fast_cost": 0.01,
            "hybrid_repair_cost": 0,
        },
        {
            "backend": "hybrid",
            "level": "l1",
            "success": True,
            "result_match": True,
            "match_detail": "exact_match",
            "execution_time": 6.0,
            "attempts": 2,
            "llm_total_tokens": 30,
            "llm_input_tokens": 25,
            "llm_output_tokens": 5,
            "accounting_input_tokens": 20,
            "accounting_output_tokens": 3,
            "accounting_total_tokens": 23,
            "model_request_count": 3,
            "sdk_num_turns": 2,
            "http_error_count": 0,
            "cost": 0.03,
            "hybrid_escalated": True,
            "hybrid_selected_phase": "repair",
            "hybrid_fast_duration_ms": 1800,
            "hybrid_repair_duration_ms": 4000,
            "hybrid_fast_input_tokens": 9,
            "hybrid_repair_input_tokens": 16,
            "hybrid_fast_cost": 0.01,
            "hybrid_repair_cost": 0.02,
        },
    ]

    report = _report(rows)

    assert report["avg_time"] == 4.0
    assert report["p50_time"] == 2.0
    assert report["p90_time"] == 6.0
    assert report["hybrid"]["escalated"] == 1
    assert report["hybrid"]["escalation_rate"] == 0.5
    assert report["hybrid"]["selected_fast"] == 1
    assert report["hybrid"]["selected_repair"] == 1
    assert report["total_tokens"] == 32
    assert report["model_request_count"] == 4
    assert report["sdk_num_turns"] == 2


def test_sdk_usage_prefers_cumulative_result_message():
    usage = _sum_usage(
        [
            {"input_tokens": 100, "output_tokens": 10, "total_tokens": 110},
            {"input_tokens": 220, "output_tokens": 20, "total_tokens": 240},
            {
                "input_tokens": 320,
                "output_tokens": 30,
                "total_tokens": 350,
                "total_cost_usd": 0.01,
                "duration_ms": 5000,
                "num_turns": 2,
            },
        ]
    )

    assert usage == {
        "input_tokens": 320,
        "output_tokens": 30,
        "total_tokens": 350,
        "cost": 0.01,
        "duration_ms": 5000,
        "num_turns": 2,
    }


def test_glm_flash_does_not_keep_sdk_claude_price():
    assert _cost_for_model("glm-4-flash", 1000, 100, 2.5) == 0.0
    assert _cost_for_model("gpt-4.1", 1000, 100, 0.0) == 0.0028
