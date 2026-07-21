import asyncio

import tableflow.analysis
import tableflow.analysis.insight_entry as insight_module
from tableflow.analysis.agents.orchestrator import AnalysisRecoveryRequired, RunArtifacts
from tableflow.analysis.insight_entry import (
    InsightEntry,
    _enrich_with_provenance,
    _needs_input_payload,
    _persist_evidence,
)
from tableflow.analysis.routing import plan_analysis
import tableflow.system.system as system_module
from tableflow.system.registry import StageRegistry
from tableflow.system.stages import run_analysis_stage
from tableflow.system.system import DataFlowSystem


def test_analysis_stage_preserves_clean_current_request(monkeypatch) -> None:
    captured = {}
    callback = lambda event: None

    class FakeEntry:
        def __init__(self, **kwargs):
            captured["init"] = kwargs

        def analyze_folder(self, data_folder, **kwargs):
            captured["data_folder"] = data_folder
            captured["call"] = kwargs
            return {"answer": "ok"}

    monkeypatch.setattr(tableflow.analysis, "InsightEntry", FakeEntry)

    result = asyncio.run(
        run_analysis_stage(
            {},
            {
                "work_dir": "/tmp/tableflow-test",
                "model_name": "one-model",
                "task": "router prompt with conversation history",
                "progress_callback": callback,
                "global_inputs": {
                    "data_folder": "/tmp/current-selection",
                    "current_request": "比较两个渠道的收入差异",
                },
            },
        )
    )

    assert result == {"answer": "ok"}
    assert captured["init"]["model_name"] == "one-model"
    assert captured["data_folder"] == "/tmp/current-selection"
    assert captured["call"]["question"] == "比较两个渠道的收入差异"
    assert captured["call"]["progress_callback"] is callback


def test_system_preserves_analysis_answer_verbatim(monkeypatch) -> None:
    async def fake_run_router(task, inputs, registry, context, **kwargs):
        context["results"]["analysis"] = {
            "answer": "企业客户贡献了 62% 的收入增量。",
            "summary": "企业客户是主要增长来源。",
        }
        return {
            "final_text": "通用路由摘要",
            "tool_calls": [{"name": "mcp__dataflow__run_analysis"}],
            "error": "",
        }

    monkeypatch.setattr(system_module, "run_router", fake_run_router)
    system = DataFlowSystem(registry=StageRegistry(), model_name="one-model")

    result = asyncio.run(system.run_async("分析收入来源", {}))

    assert result["final_text"] == "企业客户贡献了 62% 的收入增量。"
    assert result["summary"] == "企业客户是主要增长来源。"
    assert result["router_final_text"] == "通用路由摘要"


def test_analysis_internally_upgrades_once_without_changing_delivery(
    monkeypatch, tmp_path
) -> None:
    (tmp_path / "listings.csv").write_text(
        "region,price,reviews\nA,100,5\n", encoding="utf-8"
    )
    seen = []

    async def fake_run(
        folder, question, meta, inputs, cfg, route, progress_callback=None
    ):
        seen.append(route)
        artifacts = RunArtifacts(
            analysis_id=route.analysis_id,
            attempt_id=route.attempt_id,
            parent_attempt_id=route.parent_attempt_id,
            response_language=route.response_language,
            route=route.to_dict(),
        )
        if len(seen) == 1:
            raise AnalysisRecoveryRequired(
                "Reached maximum number of turns",
                kind="max_turns_no_evidence",
                artifacts=artifacts,
            )
        return (
            {
                "status": "completed",
                "response_type": route.response_type,
                "answer": "已完成。",
                "summary": "已完成。",
                "question_answers": [],
                "key_findings": [],
                "supporting_details": [],
                "recommendations": [],
                "limitations": [],
                "synthesized_insights": [],
                "raw_insights": [],
                "detailed_appendix": {
                    "analysis_plan": [],
                    "per_source": {},
                    "image_findings": [],
                    "cross_findings": [],
                },
            },
            artifacts,
        )

    monkeypatch.setattr(insight_module, "run_orchestrator", fake_run)
    result = InsightEntry(base_savedir=str(tmp_path / "runs")).analyze_folder(
        str(tmp_path),
        question="哪些区域最好，为什么？价格和评论数有关系吗？",
    )

    assert [route.execution_mode for route in seen] == ["standard", "expanded"]
    assert [route.attempt_id for route in seen] == [1, 2]
    assert seen[0].analysis_id == seen[1].analysis_id
    assert all(route.delivery_mode == "chat" for route in seen)
    assert result["status"] == "completed"
    assert len(result["_meta"]["artifacts"]["attempts"]) == 2


def test_provider_failure_becomes_needs_input_instead_of_error(
    monkeypatch, tmp_path
) -> None:
    (tmp_path / "data.csv").write_text("value\n1\n", encoding="utf-8")

    async def fake_run(
        folder, question, meta, inputs, cfg, route, progress_callback=None
    ):
        artifacts = RunArtifacts(
            analysis_id=route.analysis_id,
            attempt_id=route.attempt_id,
            response_language=route.response_language,
            route=route.to_dict(),
        )
        raise AnalysisRecoveryRequired(
            "API 401 unauthorized", kind="provider", artifacts=artifacts
        )

    monkeypatch.setattr(insight_module, "run_orchestrator", fake_run)
    result = InsightEntry(base_savedir=str(tmp_path / "runs")).analyze_folder(
        str(tmp_path), question="分析这个文件"
    )

    assert result["status"] == "needs_input"
    assert result["needs_input"]["resume_token"]
    assert result["needs_input"]["preliminary_result"]["observations"]
    assert "先说目前的初步结果" in result["answer"]
    assert {item["id"] for item in result["needs_input"]["options"]} == {
        "retry",
        "check_config",
    }
    assert "maximum" not in result["answer"].lower()


def test_provenance_links_findings_and_generates_next_questions(tmp_path) -> None:
    route = plan_analysis(
        "哪些区域生意最好？价格和评论数有关系吗？",
        [{"name": "listings.csv", "path": "/tmp/listings.csv", "category": "tabular"}],
    ).with_attempt(analysis_id="analysis123", attempt_id=1)
    artifacts = RunArtifacts(
        analysis_id="analysis123",
        attempt_id=1,
        response_language="zh-CN",
        route=route.to_dict(),
        evidence_ledger=[
            {
                "evidence_id": "ev-a1-001",
                "title": "分组计算 · listings.csv",
                "tool": "mcp__insight__groupby_agg",
                "tool_input": {
                    "path": "listings.csv",
                    "by": "region",
                    "value": "number_of_reviews",
                    "agg": "sum",
                },
                "summary": "已完成区域评论数分组",
                "explanation": "按 `region` 分组汇总 `number_of_reviews`。",
                "source": "listings.csv",
                "duration_ms": 12,
                "code": "print('reproduce')\n",
                "result": {"rows": [{"region": "A", "sum_number_of_reviews": 42}]},
            }
        ],
    )
    payload = {
        "key_findings": [
            {
                "title": "区域活跃度",
                "finding": "A 区评论数最高。",
                "evidence": ["按 region 汇总 number_of_reviews"],
                "sources": ["listings.csv"],
            }
        ],
        "question_answers": [],
        "limitations": [
            "没有真实营收和网站流量字段，当前使用评论数量作为代理；相关性不代表因果。"
        ],
        "follow_up_suggestions": [],
    }

    _enrich_with_provenance(payload, artifacts, "哪些区域生意最好？", route)
    _persist_evidence(tmp_path, artifacts)

    assert payload["key_findings"][0]["evidence_refs"] == ["ev-a1-001"]
    assert payload["evidence_traces"][0]["code"].startswith("print")
    assert payload["analysis_logic"]["actual_steps"][0]["description"].startswith("按")
    assert {item["label"] for item in payload["follow_up_suggestions"]} >= {
        "验证真实经营表现",
        "检验非线性关系",
    }
    trace_dir = tmp_path / "evidence" / "analysis123" / "ev-a1-001"
    assert (trace_dir / "code.py").exists()
    assert (trace_dir / "result.json").exists()


def test_metric_clarification_leads_with_preliminary_result() -> None:
    route = plan_analysis(
        "哪些区域生意最好？",
        [{"name": "listings.csv", "path": "/tmp/listings.csv", "category": "tabular"}],
    )
    payload = _needs_input_payload(
        "哪些区域生意最好？",
        route,
        kind="no_evidence",
    )

    preliminary = payload["needs_input"]["preliminary_result"]
    assert "房源" in " ".join(preliminary["observations"])
    assert payload["answer"].index("先说目前的初步结果") < payload["answer"].index("还需要你确认")


def test_needs_input_preliminary_result_contains_concrete_data_context(
    tmp_path,
) -> None:
    source = tmp_path / "AB_NYC_2019.csv"
    source.write_text(
        "neighbourhood_group,room_type,price,number_of_reviews,availability_365\n"
        "Manhattan,Entire home/apt,200,10,120\n"
        "Manhattan,Private room,100,5,80\n"
        "Brooklyn,Shared room,60,3,200\n",
        encoding="utf-8",
    )
    question = (
        "曼哈顿整套房型的价格和可用天数是否高于单间，"
        "从而拉低评论活跃度？"
    )
    inputs = [
        {
            "path": str(source),
            "name": source.name,
            "category": "tabular",
            "size_bytes": source.stat().st_size,
        }
    ]
    route = plan_analysis(question, inputs)

    payload = _needs_input_payload(
        question,
        route,
        kind="execution",
        inputs=inputs,
    )

    preliminary = " ".join(
        payload["needs_input"]["preliminary_result"]["observations"]
    )
    assert "AB_NYC_2019.csv" in preliminary
    assert "3 行、5 列" in preliminary
    assert "room_type" in preliminary
    assert "availability_365" in preliminary
    assert "Entire home/apt" in preliminary
    assert "已完成问题拆解和数据范围确认" not in preliminary
    assert {item["id"] for item in payload["needs_input"]["options"]} == {
        "retry_current",
        "verifiable_only",
        "select_other_files",
    }
