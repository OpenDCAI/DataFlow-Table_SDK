"""Offline controller/worker tests plus opt-in real-container isolation tests."""

import asyncio
import hashlib
import json
import os
from pathlib import Path
import sys

import pandas as pd
import pytest

from tableflow.analysis.tools.datasets import DatasetSession
from tableflow.analysis.tools.executor import DockerAnalysisExecutor, ExecutionLimit, SandboxUnavailable, run_bounded
from tableflow.analysis.tools.sandbox_worker import evaluate


IMAGE = "sha256:" + "a" * 64


def dataset(tmp_path):
    root = tmp_path / "source"
    root.mkdir()
    pd.DataFrame({"a": [1, 2, 3, 4], "b": [5, 7, 9, 11]}).to_csv(root / "data.csv", index=False)
    session = DatasetSession(root)
    return session, session.load({"path": "data.csv"})


def fake_ready(monkeypatch, executor, *, fail=None):
    calls = []
    def cli(args, timeout=10, *, config):
        calls.append(args)
        if args[0] == "info":
            return 0, json.dumps({"MemoryLimit": True, "PidsLimit": True, "CpuCfsQuota": True, "SwapLimit": True, "SecurityOptions": ["name=seccomp"]}).encode(), b""
        if args[:2] == ["image", "inspect"]:
            return 0, b'[{"Config": {}}]', b""
        if args[0] == "create":
            if fail == "create":
                return 1, b"", b"unable to create"
            return 0, b"container-id", b""
        if args[0] == "start":
            if fail == "timeout":
                raise ExecutionLimit("deadline")
            if fail == "malformed":
                return 0, b"not JSON", b""
            return 0, b'{"ok":true,"result":{"mean":10.5},"stdout":"","error":null}', b""
        if args[0] == "rm":
            return (1 if fail == "cleanup" else 0), b"", b""
        if args[0] == "inspect":
            return 0, json.dumps({"Running": False, "ExitCode": 137 if fail == "oom" else 0, "OOMKilled": fail == "oom"}).encode(), b""
        raise AssertionError(args)
    monkeypatch.setattr(executor, "_cli", cli)
    return calls


def test_no_mutable_image_tags_or_invalid_limits(tmp_path):
    for image in ("python:latest", "--privileged", "repo@sha256:abc"):
        with pytest.raises(ValueError, match="pinned"):
            DockerAnalysisExecutor(image, tmp_path)
    with pytest.raises(ValueError, match="limit"):
        DockerAnalysisExecutor(IMAGE, tmp_path, max_calls=0)


def test_preflight_failure_never_attempts_execution(monkeypatch, tmp_path):
    executor = DockerAnalysisExecutor(IMAGE, tmp_path / "artifacts")
    calls = []
    def cli(args, **kwargs):
        calls.append(args)
        return 1, b"", b"daemon unavailable"
    monkeypatch.setattr(executor, "_cli", cli)
    session, table = dataset(tmp_path)
    with pytest.raises(SandboxUnavailable):
        executor.execute(session, "raise AssertionError('never executed')", {"data": table.handle})
    assert len(calls) == 1 and calls[0][0] == "info"
    assert not (tmp_path / "artifacts").exists()


@pytest.mark.parametrize("missing", ["MemoryLimit", "PidsLimit", "CpuCfsQuota", "SwapLimit", "SecurityOptions"])
def test_preflight_requires_resource_and_seccomp_support(monkeypatch, tmp_path, missing):
    executor = DockerAnalysisExecutor(IMAGE, tmp_path)
    info = {"MemoryLimit": True, "PidsLimit": True, "CpuCfsQuota": True, "SwapLimit": True, "SecurityOptions": ["name=seccomp"]}
    info[missing] = False if missing != "SecurityOptions" else []
    monkeypatch.setattr(executor, "_cli", lambda *a, **kw: (0, json.dumps(info).encode(), b""))
    with pytest.raises(SandboxUnavailable):
        executor.preflight()


def test_docker_control_does_not_inherit_credentials_or_remote_context(monkeypatch, tmp_path):
    from tableflow.analysis.tools import executor as module
    executor = DockerAnalysisExecutor(IMAGE, tmp_path)
    executor.docker = "/usr/bin/docker"
    monkeypatch.setenv("TABLE_API_KEY", "unit-test-secret")
    monkeypatch.setenv("DOCKER_HOST", "tcp://unrelated.example:1234")
    captured = {}
    def bounded(argv, **kwargs):
        captured.update(argv=argv, **kwargs)
        return 0, b"", b""
    monkeypatch.setattr(module, "run_bounded", bounded)
    executor._cli(["info"], config=str(tmp_path))
    assert captured["argv"][captured["argv"].index("--host") + 1] == "unix:///var/run/docker.sock"
    assert set(captured["env"]) == {"PATH", "LANG"}
    assert "unit-test-secret" not in str(captured)


def test_container_policy_snapshots_audit_and_cleanup(monkeypatch, tmp_path):
    session, table = dataset(tmp_path)
    executor = DockerAnalysisExecutor(IMAGE, tmp_path / "artifacts")
    calls = fake_ready(monkeypatch, executor)
    result = executor.execute(session, 'result = {"mean": float((df.a + df.b).mean())}', {"data": table.handle})
    assert result["ok"] is True
    assert result["verification"] == "executed_not_independently_verified"
    create = next(c for c in calls if c[0] == "create")
    for flag, value in (("--network", "none"), ("--cap-drop", "ALL"), ("--user", "65534:65534"), ("--pids-limit", "64"), ("--memory", "1g"), ("--memory-swap", "1g"), ("--pull", "never")):
        assert create[create.index(flag) + 1] == value
    assert "--read-only" in create and "--privileged" not in create
    assert create[create.index("--mount") + 1].endswith("dst=/inputs,readonly")
    assert calls[-1][:2] == ["rm", "--force"]
    artifact = Path(result["artifact_path"])
    saved = json.loads((artifact / "manifest.json").read_text())
    raw = (artifact / "dataset-0.json").read_bytes()
    assert hashlib.sha256(raw).hexdigest() == saved["datasets"]["data"]["snapshot_sha256"]
    assert json.loads((artifact / "outcome.json").read_text())["ok"]
    assert session.load({"path": table.handle}).frame.equals(table.frame)


@pytest.mark.parametrize("failure", ["timeout", "malformed", "create", "cleanup", "oom"])
def test_failure_paths_cleanup_or_surface_cleanup_failure(monkeypatch, tmp_path, failure):
    session, table = dataset(tmp_path)
    executor = DockerAnalysisExecutor(IMAGE, tmp_path / "artifacts")
    calls = fake_ready(monkeypatch, executor, fail=failure)
    if failure in {"create", "cleanup"}:
        with pytest.raises(SandboxUnavailable):
            executor.execute(session, "result = {}", {"data": table.handle})
    else:
        result = executor.execute(session, "result = {}", {"data": table.handle})
        assert result["ok"] is False
    assert calls[-1][:2] == ["rm", "--force"]
    if failure == "cleanup":
        count = len(calls)
        with pytest.raises(SandboxUnavailable, match="disabled"):
            executor.execute(session, "result = {}", {"data": table.handle})
        assert len(calls) == count


def test_call_limit_and_unknown_handles(monkeypatch, tmp_path):
    session, table = dataset(tmp_path)
    executor = DockerAnalysisExecutor(IMAGE, tmp_path / "artifacts", max_calls=1)
    fake_ready(monkeypatch, executor)
    with pytest.raises(ValueError, match="unknown dataset"):
        executor.execute(session, "result = {}", {"data": "dataset://wrong"})
    executor.execute(session, "result = {}", {"data": table.handle})
    with pytest.raises(ExecutionLimit, match="budget"):
        executor.execute(session, "result = {}", {"data": table.handle})


def test_bounded_process_timeout_and_output():
    # These are fixed benign commands, never generated code.
    rc, out, _ = run_bounded([sys.executable, "-c", "print('ok')"], timeout=5, env={})
    assert rc == 0 and out.strip() == b"ok"
    with pytest.raises(ExecutionLimit, match="output"):
        run_bounded([sys.executable, "-c", "print('x' * 10000)"], timeout=5, output_limit=100, env={})
    with pytest.raises(ExecutionLimit, match="deadline"):
        run_bounded([sys.executable, "-c", "import time; time.sleep(5)"], timeout=0.1, env={})


def test_fixed_trusted_worker_programs_compute_statistics_and_recover(tmp_path):
    # Unit tests exercise only fixed trusted Python. Untrusted code is sent to
    # Docker by production; this function is not a host fallback backend.
    frame = pd.DataFrame({"a": [1, 2, 3, 4], "b": [5, 7, 9, 11]})
    frame.to_json(tmp_path / "data.json", orient="table", index=False)
    request = {"datasets": [{"name": "data", "file": "data.json"}], "code": "result = missing_name"}
    failed = evaluate(request, tmp_path)
    assert failed["ok"] is False and failed["error"]["type"] == "NameError"
    request["code"] = 'result = {"mean": float((df.a + df.b).mean()), "std": float((df.a + df.b).std(ddof=1))}'
    fixed = evaluate(request, tmp_path)
    assert fixed["ok"] and fixed["result"]["mean"] == 10.5
    assert fixed["result"]["std"] == pytest.approx(3.8729833462)
    pytest.importorskip("scipy")
    pytest.importorskip("sklearn")
    request["code"] = "from scipy.stats import shapiro\nfrom sklearn.linear_model import LinearRegression\nm = LinearRegression().fit(df[['a']], df.b)\nresult = {'slope': float(m.coef_[0]), 'pvalue': float(shapiro(df.a).pvalue)}"
    result = evaluate(request, tmp_path)
    assert result["ok"] and result["result"]["slope"] == pytest.approx(2)
    assert 0 <= result["result"]["pvalue"] <= 1


def test_worker_rejects_non_json_and_missing_metrics(tmp_path):
    for code in ("print('no metrics')", "result = float('nan')", "result = {'a': float('nan')}", "result = {'a': 'x' * 20000}"):
        assert evaluate({"code": code, "datasets": []}, tmp_path)["ok"] is False


def test_agent_options_only_expose_execution_after_successful_preflight(monkeypatch, tmp_path):
    from tableflow.analysis.agents import orchestrator
    from tableflow.analysis.config import RunConfig
    from tableflow.analysis.routing import plan_analysis

    servers = []
    monkeypatch.setattr(orchestrator, "build_insight_mcp_server", lambda tools, **kw: servers.append((tools, kw)) or {})
    route = plan_analysis("mean", [{"category": "tabular"}])
    emitter = orchestrator._ProgressEmitter(orchestrator.RunArtifacts(), None)
    cfg = RunConfig(sandbox_image=None)
    options = orchestrator._build_options(cfg, route, emitter, tmp_path)
    assert "mcp__insight__execute_analysis" not in options.allowed_tools
    monkeypatch.setattr(orchestrator.DockerAnalysisExecutor, "preflight", lambda self: None)
    cfg.sandbox_image = IMAGE
    options = orchestrator._build_options(cfg, route, emitter, tmp_path)
    assert "mcp__insight__execute_analysis" in options.allowed_tools
    assert servers[-1][1]["executor"].image == IMAGE
    assert emitter.artifacts.runtime_config["sandbox"]["image"] == IMAGE
    assert "mcp__insight__execute_analysis" in emitter.artifacts.runtime_config["effective_allowed_tools"]
    assert options.tools == []
    def unavailable(self):
        raise SandboxUnavailable("daemon is down")
    monkeypatch.setattr(orchestrator.DockerAnalysisExecutor, "preflight", unavailable)
    count = len(servers)
    with pytest.raises(SandboxUnavailable):
        orchestrator._build_options(cfg, route, emitter, tmp_path)
    assert len(servers) == count


def test_public_entry_explicit_disable_overrides_environment(monkeypatch):
    from tableflow.analysis import InsightEntry
    monkeypatch.setenv("INSIGHT_SANDBOX_IMAGE", IMAGE)
    assert InsightEntry().config.sandbox_image == IMAGE
    assert InsightEntry(sandbox_image="").config.sandbox_image is None


def test_mcp_executor_is_opt_in_and_uses_full_view(monkeypatch, tmp_path):
    from mcp import types
    from tableflow.analysis.tools.insight_tools import build_insight_mcp_server

    session, table = dataset(tmp_path)
    executor = DockerAnalysisExecutor(IMAGE, tmp_path / "artifacts")
    fake_ready(monkeypatch, executor)
    server = build_insight_mcp_server(workspace_root=session.workspace_root, executor=executor)["instance"]
    disabled = build_insight_mcp_server(workspace_root=session.workspace_root)["instance"]
    async def run():
        listed = (await disabled.request_handlers[types.ListToolsRequest](types.ListToolsRequest(method="tools/list"))).root.tools
        assert "execute_analysis" not in {t.name for t in listed}
        async def call(name, args):
            return (await server.request_handlers[types.CallToolRequest](types.CallToolRequest(method="tools/call", params=types.CallToolRequestParams(name=name, arguments=args)))).root
        opened = await call("pandas_query", {"path": "data.csv", "expr": "a > 1", "limit": 1})
        handle = json.loads(opened.content[0].text)["dataset_id"]
        response = await call("execute_analysis", {"code": "result = {}", "datasets": {"data": handle}})
        assert not response.isError
        artifact = Path(json.loads(response.content[0].text)["artifact_path"])
        saved = pd.read_json(artifact / "dataset-0.json", orient="table")
        assert len(saved) == 3
    asyncio.run(run())


@pytest.mark.skipif(not os.environ.get("TABLEFLOW_TEST_SANDBOX_IMAGE"), reason="requires local Docker daemon and pinned image")
def test_real_container_calculation_and_isolation(tmp_path):
    session, table = dataset(tmp_path)
    executor = DockerAnalysisExecutor(os.environ["TABLEFLOW_TEST_SANDBOX_IMAGE"], tmp_path / "artifacts", timeout=15)
    code = """import os, socket
from pathlib import Path
from scipy.stats import shapiro
from sklearn.linear_model import LinearRegression
blocked_write = False
try:
    Path('/inputs/forbidden').write_text('bad')
except OSError:
    blocked_write = True
blocked_network = False
try:
    socket.create_connection(('1.1.1.1', 443), timeout=1)
except OSError:
    blocked_network = True
m = LinearRegression().fit(df[['a']], df.b)
result = {'uid': os.getuid(), 'write_blocked': blocked_write,
          'network_blocked': blocked_network, 'key_present': 'TABLE_API_KEY' in os.environ,
          'mean': float((df.a + df.b).mean()), 'slope': float(m.coef_[0]),
          'pvalue': float(shapiro(df.a).pvalue)}
"""
    result = executor.execute(session, code, {"data": table.handle})
    assert result["ok"], result
    assert result["result"]["uid"] == 65534
    assert result["result"]["write_blocked"] and result["result"]["network_blocked"]
    assert not result["result"]["key_present"]
    assert result["result"]["mean"] == 10.5
    assert result["result"]["slope"] == pytest.approx(2)
    timeout_executor = DockerAnalysisExecutor(executor.image, tmp_path / "timeout", timeout=1)
    result = timeout_executor.execute(session, "while True: pass", {"data": table.handle})
    assert not result["ok"] and result["error"]["type"] == "execution_limit"
