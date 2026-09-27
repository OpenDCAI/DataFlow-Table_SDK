import asyncio
import json
import importlib.util
from pathlib import Path

import pandas as pd
import pytest

from tableflow.analysis import InsightEntry
from tableflow.analysis.config import RunConfig
from tableflow.analysis.prompts.system_prompts import analysis_output_schema, build_orchestrator_system
from tableflow.analysis.routing import plan_analysis


def test_compact_output_keeps_public_schema_and_all_report_text(monkeypatch):
    from tableflow.analysis.agents.orchestrator import _normalize_payload
    from tableflow_bench.analysis.evaluation import report_text
    monkeypatch.delenv("INSIGHT_EFFICIENCY_MODE", raising=False)
    assert RunConfig().efficiency_mode == "off"
    assert InsightEntry(efficiency_mode="compact").config.efficiency_mode == "compact"
    with pytest.raises(ValueError):
        RunConfig(efficiency_mode="truncate")
    route = plan_analysis("compare", [{"category": "tabular"}])
    body = "Full report: A=12, B=17, difference=5. Source: data.csv. Limitation: one year."
    payload = _normalize_payload({"answer": body, "summary": "B exceeds A."}, route)
    assert payload["answer"] == body and body in report_text(payload)
    assert set(analysis_output_schema()["required"]) <= payload.keys()
    assert payload["question_answers"] == [] and payload["key_findings"] == []
    assert payload["response_type"] == route.response_type
    assert set(analysis_output_schema(True)["required"]) == {"answer", "summary"}
    assert "analysis_checks" not in payload


def test_compact_prompt_is_smaller_and_preserves_data_and_answer_requirements():
    route = plan_analysis("compare yearly rates", [{"category": "tabular"}])
    full = build_orchestrator_system(route)
    compact = build_orchestrator_system(route, compact=True)
    assert len(compact) < len(full) * .7
    assert "COMPLETE requested analysis/report" in compact
    assert "ALL matching rows" in compact
    assert "question_answers" not in compact and "follow_up_suggestions" not in compact
    assert len(json.dumps(analysis_output_schema(True))) < len(json.dumps(analysis_output_schema())) * .3


def test_compact_refinement_keeps_two_fields_and_generic_scope_rules():
    route = plan_analysis("compare groups", [{"category": "tabular"}])
    prompt = build_orchestrator_system(route, compact=True)
    assert "do not substitute a parent" in prompt
    assert "Identify row grain and denominators" in prompt
    assert "Do not invent composite scores" in prompt
    assert "Compute ranks, differences" in prompt
    assert set(analysis_output_schema(True)["properties"]) == {"answer", "summary"}
    assert all(task not in prompt for task in ("en-64", "zh-137", "DABench", "T2RBench", "gold"))


def test_refinement_refuses_gateway_change(monkeypatch, tmp_path):
    import dotenv
    scripts = Path(__file__).resolve().parents[2] / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    spec = importlib.util.spec_from_file_location("efficiency_probe", scripts / "t2r_efficiency_probe.py")
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    for name in ("TABLE_API_URL", "TABLE_API_KEY", "TABLEFLOW_PROXY_OPENAI_API_BASE", "TABLEFLOW_PROXY_OPENAI_API_KEY", "OPENAI_TARGET_MODEL"):
        monkeypatch.setenv(name, "test-fixture")
    monkeypatch.setattr(dotenv, "dotenv_values", lambda *a, **k: {"TABLE_API_URL": "https://example.invalid/v1", "TABLE_API_KEY": "test-key"})
    monkeypatch.setattr(module, "preflight", lambda *a: {"ready": True, "status": 200})
    (tmp_path / "previous_gateway_manifest.json").write_text(json.dumps({"base_url_sha256": "different"}))
    with pytest.raises(ValueError, match="same TABLE endpoint"):
        module.configure_gateway(tmp_path, tmp_path / "unused", require_same_base=True)
    assert not (tmp_path / "gateway_manifest.json").exists()


def test_compact_options_used_in_agent_and_recovery_without_quality_mode(tmp_path):
    from tableflow.analysis.agents import orchestrator as module
    cfg = RunConfig(efficiency_mode="compact", execution_backend="local", execution_budget="extended", max_turns=40)
    route = plan_analysis("mean", [{"category": "tabular"}])
    emitter = module._ProgressEmitter(module.RunArtifacts(), None)
    options = module._build_options(cfg, route, emitter, tmp_path)
    recovery = module._build_no_tool_options(cfg, route, max_turns=3)
    assert options.output_format["schema"] == recovery.output_format["schema"] == analysis_output_schema(True)
    assert emitter.artifacts.runtime_config["efficiency_mode"] == "compact"
    assert options.max_turns == min(40, route.max_turns)
    assert "quality_mode" not in emitter.artifacts.runtime_config


def test_compact_preview_is_bounded_but_computations_use_all_rows(tmp_path):
    from mcp import types
    from tableflow.analysis.tools.insight_tools import build_insight_mcp_server
    from tableflow.analysis.tools.local_executor import LocalAnalysisExecutor
    pd.DataFrame({"v": list(range(100))}).to_csv(tmp_path / "data.csv", index=False)
    executor = LocalAnalysisExecutor(tmp_path / "artifacts")
    server = build_insight_mcp_server(workspace_root=tmp_path, executor=executor, compact=True)["instance"]
    async def run():
        async def call(name, args):
            response = (await server.request_handlers[types.CallToolRequest](types.CallToolRequest(method="tools/call",
                params=types.CallToolRequestParams(name=name, arguments=args)))).root
            assert not response.isError
            return json.loads(response.content[0].text)
        preview = await call("pandas_query", {"path": "data.csv"})
        assert len(preview["rows"]) == 10
        explicit = await call("pandas_query", {"path": "data.csv", "limit": 15})
        assert len(explicit["rows"]) == 15
        computed = await call("execute_analysis", {"datasets": {"data": preview["dataset_id"]},
            "code": "import json\nresult = {'rows': len(df), 'mean': float(df.v.mean())}\nprint(json.dumps(result))"})
        assert computed["result"] == {"rows": 100, "mean": 49.5}
        assert computed["stdout"] == "" and computed["stdout_in_artifact"] is True
        extra = await call("execute_analysis", {"datasets": {"data": preview["dataset_id"]},
            "code": "result = {'rows': len(df)}\nprint('additional finding: min=0')"})
        assert "additional finding" in extra["stdout"]
        distinct = await call("execute_analysis", {"datasets": {"data": preview["dataset_id"]},
            "code": "result = {'value': False}\nprint('{\"value\": 0}')"})
        assert distinct["stdout"] and "stdout_in_artifact" not in distinct
    asyncio.run(run())
