import asyncio

from tableflow.analysis.agents.orchestrator import (
    RunArtifacts,
    _ProgressEmitter,
    _build_hooks,
    _normalize_payload,
    _result_error,
    _language_mismatch,
    _reproducible_code,
    _trace_explanation,
    _tool_result_summary,
)
from tableflow.analysis.routing import plan_analysis


def _inputs(count: int = 1, category: str = "tabular") -> list[dict]:
    return [
        {
            "name": f"source_{index}.csv",
            "path": f"/tmp/source_{index}.csv",
            "category": category,
            "size_bytes": 128,
        }
        for index in range(count)
    ]


def test_narrow_metric_question_uses_direct_route() -> None:
    route = plan_analysis("平均收入是多少？", _inputs())

    assert route.mode == "direct"
    assert route.response_type == "direct_answer"
    assert route.report_required is False
    assert "Agent" not in route.allowed_tools
    assert route.execution_mode == "quick"
    assert route.delivery_mode == "chat"
    assert route.evidence_soft_limit == 3
    assert route.evidence_hard_limit == 5


def test_quick_multi_source_analysis_uses_focused_route() -> None:
    route = plan_analysis("帮我简单分析一下这些数据", _inputs(5))

    assert route.mode == "focused"
    assert route.response_type == "brief_analysis"
    assert route.report_required is False


def test_open_ended_multi_source_analysis_uses_deep_route() -> None:
    route = plan_analysis("这些数据有什么洞察？", _inputs(5))

    assert route.mode == "deep"
    assert route.execution_mode == "expanded"
    assert route.delivery_mode == "chat"
    assert route.response_type == "brief_analysis"
    assert route.report_required is False
    assert "Agent" in route.allowed_tools


def test_explicit_report_forces_deep_route() -> None:
    route = plan_analysis("请形成完整经营分析报告", _inputs())

    assert route.execution_mode == "standard"
    assert route.delivery_mode == "report"
    assert route.report_required is True


def test_multi_question_chinese_request_uses_standard_chat_route() -> None:
    route = plan_analysis(
        "哪些区域生意最好，为什么？哪些区域流量更大，为什么？价格和评论数有关系吗？",
        _inputs(),
    )

    assert route.execution_mode == "standard"
    assert route.delivery_mode == "chat"
    assert route.response_language == "zh-CN"
    assert len(route.subquestions) == 3
    assert route.evidence_soft_limit == 10
    assert route.evidence_hard_limit == 14


def test_tool_palette_follows_input_categories() -> None:
    route = plan_analysis(
        "图片里主要表达了什么？",
        [
            {
                "name": "chart.png",
                "path": "/tmp/chart.png",
                "category": "image",
                "size_bytes": 256,
            }
        ],
    )

    assert "mcp__insight__describe_image" in route.allowed_tools
    assert "mcp__insight__groupby_agg" not in route.allowed_tools


def test_legacy_payload_is_upgraded_without_fixed_labels() -> None:
    route = plan_analysis("简单分析", _inputs())
    payload = _normalize_payload(
        {
            "summary": "收入主要来自企业客户。",
            "synthesized_insights": ["企业客户贡献 62% 收入。"],
            "raw_insights": [],
            "detailed_appendix": {
                "per_source": {
                    "sales.csv": {
                        "summary": "销售汇总",
                        "insights": ["企业客户贡献 62% 收入。"],
                    }
                }
            },
        },
        route,
    )

    assert payload["answer"].startswith("收入主要来自企业客户")
    assert payload["key_findings"][0]["finding"] == "企业客户贡献 62% 收入。"
    assert payload["detailed_appendix"]["per_source"]["sales.csv"]["findings"]


def test_tool_result_summary_exposes_safe_intermediate_result() -> None:
    response = {
        "content": [
            {
                "type": "text",
                "text": '{"groups": 12, "rows": [{"region": "华东"}]}',
            }
        ]
    }

    assert _tool_result_summary("mcp__insight__groupby_agg", response) == (
        "已完成分组，得到 12 个结果组"
    )


def test_provider_error_is_not_returned_as_an_analysis_answer() -> None:
    class Result:
        is_error = True
        result = "Invalid API key"
        errors = []
        api_error_status = 401
        subtype = "error_during_execution"

    assert _result_error(Result()) == (
        "Invalid API key; api_error_status=401; subtype=error_during_execution"
    )


def test_structured_success_wins_over_inconsistent_error_flag() -> None:
    class Result:
        is_error = True
        subtype = "success"
        structured_output = {"answer": "ok"}

    assert _result_error(Result()) == ""


def test_direct_route_enforces_tool_budget() -> None:
    route = plan_analysis("平均收入是多少？", _inputs())
    artifacts = RunArtifacts(route=route.to_dict())
    emitter = _ProgressEmitter(artifacts, None)
    callback = _build_hooks(emitter, route)["PreToolUse"][0].hooks[0]

    async def run_calls() -> list[dict]:
        outputs = []
        for index in range(route.tool_budget + 1):
            outputs.append(
                await callback(
                    {
                        "tool_name": "mcp__insight__describe_table",
                        "tool_use_id": f"tool-{index}",
                        "tool_input": {"path": "/tmp/source.csv"},
                    },
                    None,
                    {},
                )
            )
        return outputs

    outputs = asyncio.run(run_calls())

    assert outputs[-1]["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert artifacts.events[-1]["title"] == "关键证据已准备，正在整理结论"
    assert artifacts.events[-1]["status"] == "running"
    assert "预算" not in artifacts.events[-1]["title"]


def test_structured_output_does_not_consume_evidence_budget() -> None:
    route = plan_analysis("平均收入是多少？", _inputs())
    artifacts = RunArtifacts(route=route.to_dict())
    emitter = _ProgressEmitter(artifacts, None)
    callback = _build_hooks(emitter, route)["PreToolUse"][0].hooks[0]

    result = asyncio.run(
        callback(
            {
                "tool_name": "StructuredOutput",
                "tool_use_id": "final-answer",
                "tool_input": {},
            },
            None,
            {},
        )
    )

    assert result == {}
    assert emitter.tool_call_count == 0


def test_response_language_comes_from_current_question() -> None:
    zh_route = plan_analysis("价格和评论数量有什么关系？", _inputs())
    en_route = plan_analysis("How are price and review count related?", _inputs())

    assert zh_route.response_language == "zh-CN"
    assert en_route.response_language == "en"
    assert _language_mismatch(
        {
            "answer": "This answer contains many English words and does not match the requested response language at all.",
            "summary": "The response is written entirely in English despite a Chinese user question.",
            "key_findings": [],
        },
        "zh-CN",
    )


def test_groupby_trace_contains_reproducible_code() -> None:
    code = _reproducible_code(
        "mcp__insight__groupby_agg",
        {
            "path": "listings.csv",
            "by": "neighbourhood_group",
            "value": "number_of_reviews",
            "agg": "sum",
            "limit": 20,
        },
    )

    assert "pd.read_csv(path)" in code
    assert "groupby(['neighbourhood_group']" in code
    assert "['number_of_reviews'].agg('sum')" in code
    explanation = _trace_explanation(
        "mcp__insight__groupby_agg",
        {
            "path": "listings.csv",
            "by": "neighbourhood_group",
            "value": "number_of_reviews",
            "agg": "sum",
        },
    )
    assert "按 `neighbourhood_group` 分组" in explanation
    assert "`number_of_reviews`" in explanation
