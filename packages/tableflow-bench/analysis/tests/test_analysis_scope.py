import asyncio
import json

import pandas as pd
import pytest

from tableflow.analysis.tools.datasets import DatasetSession
from tableflow.analysis.tools.scope import category_inventory, prepare_scope, require_scoped_inputs


def fixture(tmp_path):
    pd.DataFrame({"region": ["north", "north", "south", "south"],
                  "category": ["A", "B", "A", "C"], "value": [10, 20, 30, 40]}).to_csv(tmp_path / "data.csv", index=False)
    session = DatasetSession(tmp_path)
    data = session.load({"path": "data.csv"})
    return session, data


def scope_args(handle, where="region == 'north'"):
    return {"population": "north region", "questions": ["Compare categories", "Compute the total"],
            "datasets": [{"path": handle, "where": where, "dimensions": ["region", "category"]}]}


def test_scope_filters_full_data_and_preserves_raw_levels(tmp_path):
    session, data = fixture(tmp_path)
    response = prepare_scope(session, scope_args(data.handle))
    scoped = response["datasets"][0]
    assert scoped["rows"] == 2 and scoped["rows_excluded"] == 2
    assert scoped["analysis_scope"]["rows_before"] == 4 and scoped["analysis_scope"]["rows_after"] == 2
    levels = scoped["category_inventory"]["columns"][1]["levels"]
    assert {x["value"] for x in levels} == {"A", "B"}
    view = session.load({"path": scoped["dataset_id"]})
    assert view.frame.value.sum() == 30
    assert len(data.frame) == 4 and data.analysis_scope is None
    assert require_scoped_inputs(session, {"data": view.handle})[0]["scope_id"] == response["scope_id"]


def test_scoped_child_views_keep_scope_and_lineage(tmp_path):
    session, data = fixture(tmp_path)
    prepare_scope(session, scope_args(data.handle, ""))
    child = session.view(data, where="value > 20", columns=["category", "value"])
    assert child.analysis_scope["derived_view"]["rows_output"] == 2
    assert require_scoped_inputs(session, {"view": child.handle})[0]["rows"] == 2
    meta = child.metadata(); meta["analysis_scope"]["questions"].clear()
    assert child.analysis_scope["questions"]


def test_reject_unscoped_empty_or_unknown_dimensions(tmp_path):
    session, data = fixture(tmp_path)
    with pytest.raises(ValueError, match="prepare_analysis"):
        require_scoped_inputs(session, {"data": data.handle})
    with pytest.raises(ValueError, match="zero rows"):
        prepare_scope(session, scope_args(data.handle, "region == 'absent'"))
    args = scope_args(data.handle); args["datasets"][0]["dimensions"] = ["invented"]
    with pytest.raises(ValueError, match="existing"):
        prepare_scope(session, args)
    assert data.analysis_scope is None


def test_category_inventory_keeps_null_and_truncation_explicit():
    frame = pd.DataFrame({"category": [None, "None", *map(str, range(20))], "value": range(22)})
    profile = category_inventory(frame, ["category"], level_limit=30)["columns"][0]
    assert profile["distinct_non_null"] == 21 and profile["missing_rows"] == 1
    assert any(v["value"] is None for v in profile["levels"])
    assert any(v["value"] == "None" for v in profile["levels"])
    assert category_inventory(frame, ["category"], level_limit=2)["columns"][0]["levels_truncated"]


def test_oversized_scope_does_not_erase_previous_declaration(monkeypatch, tmp_path):
    from tableflow.analysis.tools import scope as module
    session, data = fixture(tmp_path)
    prepare_scope(session, scope_args(data.handle, ""))
    previous = data.metadata()["analysis_scope"]
    monkeypatch.setattr(module, "category_inventory", lambda *a: {"oversize": "x" * 30000})
    with pytest.raises(ValueError, match="too large"):
        prepare_scope(session, scope_args(data.handle, ""))
    assert data.analysis_scope == previous


def test_actual_mcp_scope_gate_full_rows_and_execution(tmp_path):
    from mcp import types
    from tableflow.analysis.tools.insight_tools import build_insight_mcp_server
    from tableflow.analysis.tools.local_executor import LocalAnalysisExecutor
    fixture(tmp_path)
    executor = LocalAnalysisExecutor(tmp_path / "executions")
    server = build_insight_mcp_server(workspace_root=tmp_path, executor=executor, compact=True, scope_required=True)["instance"]
    async def test():
        async def call(name, args):
            return (await server.request_handlers[types.CallToolRequest](types.CallToolRequest(method="tools/call",
                params=types.CallToolRequestParams(name=name, arguments=args)))).root
        described = await call("describe_table", {"path": "data.csv"})
        info = json.loads(described.content[0].text)
        assert info["category_inventory"]["columns"]
        raw = info["dataset_id"]
        denied = await call("execute_analysis", {"datasets": {"data": raw}, "code": "result = {'n': len(df)}"})
        assert denied.isError and executor.calls == 0
        prepared = await call("prepare_analysis", scope_args(raw))
        assert not prepared.isError
        handle = json.loads(prepared.content[0].text)["datasets"][0]["dataset_id"]
        computed = await call("execute_analysis", {"datasets": {"data": handle}, "code": "result = {'n': len(df), 'sum': int(df.value.sum()), 'categories': sorted(df.category.unique().tolist())}"})
        result = json.loads(computed.content[0].text)
        assert result["result"] == {"n": 2, "sum": 30, "categories": ["A", "B"]}
        assert result["analysis_scopes"][0]["questions"] == ["Compare categories", "Compute the total"]
    asyncio.run(test())


def test_scope_mode_opt_in_and_effective_tool_options(tmp_path):
    from tableflow.analysis import InsightEntry
    from tableflow.analysis.agents import orchestrator as module
    from tableflow.analysis.config import RunConfig
    from tableflow.analysis.routing import plan_analysis
    cfg = RunConfig(scope_mode="declared", execution_backend="local", efficiency_mode="compact")
    route = plan_analysis("compare", [{"category": "tabular"}])
    emitter = module._ProgressEmitter(module.RunArtifacts(), None)
    options = module._build_options(cfg, route, emitter, tmp_path)
    assert "mcp__insight__prepare_analysis" in options.allowed_tools
    assert set(options.output_format["schema"]["required"]) == {"answer", "summary"}
    assert emitter.artifacts.runtime_config["scope_mode"] == "declared"
    cfg.scope_mode = "off"
    assert "mcp__insight__prepare_analysis" not in module._build_options(cfg, route, emitter, tmp_path).allowed_tools
    assert InsightEntry(scope_mode="declared").config.scope_mode == "declared"
    with pytest.raises(ValueError):
        RunConfig(scope_mode="automatic_truth")
