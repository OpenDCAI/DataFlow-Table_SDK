import asyncio
import json
from pathlib import Path

import pandas as pd
import pytest

from tableflow.analysis.tools.datasets import DatasetSession
from tableflow.analysis.tools.executor import ExecutionLimit
from tableflow.analysis.tools.local_executor import LocalAnalysisExecutor


def fixture_data(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    pd.DataFrame({"a": [1, 2, 3, 4], "b": [5, 7, 9, 11]}).to_csv(source / "data.csv", index=False)
    session = DatasetSession(source)
    return session, session.load({"path": "data.csv"})


def test_real_local_calculation_error_correction_and_credentials(monkeypatch, tmp_path):
    monkeypatch.setenv("TABLE_API_KEY", "test-secret")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-secret")
    session, table = fixture_data(tmp_path)
    executor = LocalAnalysisExecutor(tmp_path / "artifacts")
    failed = executor.execute(session, "result = {'mean': float(df['missing'].mean())}", {"data": table.handle})
    assert not failed["ok"] and failed["error"]["type"] == "KeyError"
    code = """import os
from scipy.stats import shapiro
from sklearn.linear_model import LinearRegression
values = df['a'] + df['b']
model = LinearRegression().fit(df[['a']], df['b'])
result = {'mean': float(values.mean()), 'std': float(values.std(ddof=1)),
          'coef': float(model.coef_[0]), 'p': float(shapiro(values).pvalue),
          'has_key': any('API_KEY' in k for k in os.environ)}
"""
    result = executor.execute(session, code, {"data": table.handle})
    assert result["ok"] and result["result"]["mean"] == 10.5
    assert result["result"]["coef"] == pytest.approx(2)
    assert result["result"]["std"] == pytest.approx(pd.Series([6, 9, 12, 15]).std())
    assert not result["result"]["has_key"]
    assert result["security_isolation"] is False
    assert (Path(result["artifact_path"]) / "outcome.json").exists()
    assert pd.read_csv(session.workspace_root / "data.csv").a.tolist() == [1, 2, 3, 4]


def test_local_timeout_and_call_budget(tmp_path):
    session, table = fixture_data(tmp_path)
    executor = LocalAnalysisExecutor(tmp_path / "artifacts", timeout=2, max_calls=1)
    result = executor.execute(session, "import time; time.sleep(20)", {"data": table.handle})
    assert not result["ok"] and result["error"]["type"] == "execution_limit"
    with pytest.raises(ExecutionLimit, match="budget"):
        executor.execute(session, "result = {}", {"data": table.handle})


def test_local_execution_rejects_unknown_inputs_before_spending_budget(tmp_path):
    session, _ = fixture_data(tmp_path)
    executor = LocalAnalysisExecutor(tmp_path / "artifacts")
    with pytest.raises(ValueError):
        executor.execute(session, "result = {}", {"data": "data.csv"})
    assert executor.calls == 0


def test_local_backend_explicit_configuration_and_agent_tools(monkeypatch, tmp_path):
    from tableflow.analysis import InsightEntry
    from tableflow.analysis.agents import orchestrator
    from tableflow.analysis.config import RunConfig
    from tableflow.analysis.routing import plan_analysis

    monkeypatch.setenv("INSIGHT_EXECUTION_BACKEND", "local")
    assert InsightEntry().config.effective_execution_backend == "local"
    assert InsightEntry(execution_backend="disabled").config.effective_execution_backend == "disabled"
    cfg = RunConfig(execution_backend="local", sandbox_image=None)
    route = plan_analysis("mean", [{"category": "tabular"}])
    emitter = orchestrator._ProgressEmitter(orchestrator.RunArtifacts(), None)
    options = orchestrator._build_options(cfg, route, emitter, tmp_path)
    assert "mcp__insight__execute_analysis" in options.allowed_tools
    assert emitter.artifacts.runtime_config["sandbox"]["backend"] == "local"
    assert emitter.artifacts.runtime_config["sandbox"]["security_isolation"] is False
    assert options.max_turns == min(cfg.max_turns, route.max_turns)
    cfg.allowed_tools.remove("mcp__insight__execute_analysis")
    options = orchestrator._build_options(cfg, route, emitter, tmp_path)
    assert "mcp__insight__execute_analysis" not in options.allowed_tools


def test_real_local_execution_via_mcp_on_complete_filtered_snapshot(tmp_path):
    from mcp import types
    from tableflow.analysis.tools.insight_tools import build_insight_mcp_server

    session, _ = fixture_data(tmp_path)
    executor = LocalAnalysisExecutor(tmp_path / "artifacts")
    server = build_insight_mcp_server(workspace_root=session.workspace_root, executor=executor)["instance"]

    async def run():
        async def call(name, args):
            return (await server.request_handlers[types.CallToolRequest](types.CallToolRequest(
                method="tools/call", params=types.CallToolRequestParams(name=name, arguments=args)))).root
        opened = await call("pandas_query", {"path": "data.csv", "expr": "a > 1", "limit": 1})
        handle = json.loads(opened.content[0].text)["dataset_id"]
        response = await call("execute_analysis", {"code": "result = {'n': len(df), 'mean': float(df.a.mean())}", "datasets": {"data": handle}})
        assert not response.isError
        assert json.loads(response.content[0].text)["result"] == {"n": 3, "mean": 3.0}
    asyncio.run(run())
