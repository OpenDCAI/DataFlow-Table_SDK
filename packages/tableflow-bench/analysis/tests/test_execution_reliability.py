import gzip
import hashlib
import json

import numpy as np
import pandas as pd
import pytest

from tableflow.analysis.tools.datasets import DatasetSession
from tableflow.analysis.tools.executor import ExecutionLimit
from tableflow.analysis.tools.local_executor import LocalAnalysisExecutor
from tableflow.analysis.tools.sandbox_worker import evaluate, normalize_result
from tableflow.analysis.tools.snapshots import write_snapshots


def test_numpy_missing_and_nonfinite_are_explicit_not_zero():
    value, notes = normalize_result({"n": np.int64(3), "x": np.float32(1.5), "ok": np.bool_(True),
                                     "values": np.array([1.0, np.nan, np.inf, -np.inf]), "na": pd.NA, "nat": pd.NaT})
    assert value == {"n": 3, "x": 1.5, "ok": True, "values": [1, None, None, None], "na": None, "nat": None}
    assert notes["nonfinite_to_null"] == 3 and notes["missing_to_null"] == 2
    assert len(notes["nonfinite_paths"]) == 3
    json.dumps(value, allow_nan=False)


def test_tuple_keys_preserve_structure_and_no_string_key_collisions():
    result, notes = normalize_result({"groups": {("a", 2020): np.int64(3), 1: 4, "1": 5}})
    assert result["groups"] == {"__type__": "keyed_entries", "entries": [
        {"key": ["a", 2020], "value": 3}, {"key": 1, "value": 4}, {"key": "1", "value": 5}]}
    assert notes["keyed_mappings"] == 1


def test_result_cycles_large_arrays_and_unsupported_objects_rejected():
    cycle = {}; cycle["self"] = cycle
    for item in (cycle, {"x": object()}, {"data": pd.DataFrame({"a": [1]})}, {"x": np.zeros(20001)}):
        with pytest.raises((ValueError, TypeError)):
            normalize_result(item)
    assert not evaluate({"datasets": [], "code": "result = {'x': 'x' * 20000}"}, None)["ok"]


def test_series_duplicate_index_never_silently_drops_values():
    with pytest.raises(ValueError, match="unique"):
        normalize_result({"values": pd.Series([1, 2], index=["same", "same"])})
    value, _ = normalize_result({"values": pd.Series([1, 2], index=["a", "b"])})
    assert value == {"values": {"a": 1, "b": 2}}


def dataset(tmp_path):
    root = tmp_path / "source"; root.mkdir()
    pd.DataFrame({"x": [1.123456789, 2.0, 3.0], "s": ["a", "b", "c"]}).to_csv(root / "data.csv", index=False)
    session = DatasetSession(root)
    return session, session.load({"path": "data.csv"})


def test_gzip_snapshot_roundtrip_full_view_hash_and_size(tmp_path):
    session, data = dataset(tmp_path)
    root = tmp_path / "stage"; root.mkdir()
    artifact = tmp_path / "artifact"; artifact.mkdir()
    view = session.view(data, where="x > 1.5")
    entries, meta = write_snapshots({"data": view}, root, artifact)
    path = root / entries[0]["file"]
    with gzip.open(path, "rb") as stream:
        decoded = stream.read()
    assert len(decoded) == meta["data"]["decoded_bytes"]
    assert hashlib.sha256(path.read_bytes()).hexdigest() == meta["data"]["snapshot_sha256"]
    assert (artifact / path.name).read_bytes() == path.read_bytes()
    result = evaluate({"datasets": entries, "code": "result = {'n': len(df), 'sum': df.x.sum()}"}, root)
    assert result["ok"] and result["result"] == {"n": 2, "sum": 5}


@pytest.mark.parametrize("limits", [{"decoded_limit": 10}, {"compressed_limit": 10}])
def test_snapshot_limits_fail_without_truncation(tmp_path, limits):
    _, data = dataset(tmp_path)
    root = tmp_path / "stage"; root.mkdir()
    artifact = tmp_path / "artifact"; artifact.mkdir()
    with pytest.raises(ExecutionLimit, match="snapshot budget"):
        write_snapshots({"data": data}, root, artifact, **limits)
    assert list(artifact.iterdir()) == []


def test_real_local_process_propagates_normalization_metadata(tmp_path):
    session, data = dataset(tmp_path)
    executor = LocalAnalysisExecutor(tmp_path / "artifacts")
    outcome = executor.execute(session, "import numpy as np\nresult = {'n': np.int64(len(df)), 'missing': np.nan}", {"data": data.handle})
    assert outcome["ok"] and outcome["result"] == {"n": 3, "missing": None}
    assert outcome["normalization"]["nonfinite_to_null"] == 1


def test_extended_budget_is_bounded_explicit_and_idempotent(monkeypatch):
    from tableflow.analysis import InsightEntry
    from tableflow.analysis.config import RunConfig
    from tableflow.analysis.routing import apply_execution_budget, plan_analysis
    monkeypatch.delenv("INSIGHT_EXECUTION_BUDGET", raising=False)
    assert RunConfig().execution_budget == "balanced"
    for mode, hard, turns in (("quick", 10, 14), ("standard", 24, 30), ("expanded", 40, 40)):
        route = plan_analysis("analyze", [{"category": "tabular"}], execution_mode=mode)
        assert apply_execution_budget(route, "balanced") == route
        extended = apply_execution_budget(route, "extended")
        assert extended.evidence_hard_limit == hard and extended.max_turns == turns
        assert extended.evidence_soft_limit < extended.evidence_hard_limit
        assert apply_execution_budget(extended, "extended") == extended
        assert extended.subquestions == route.subquestions
    cfg = InsightEntry(execution_budget="extended", max_turns=40).config
    assert cfg.execution_max_calls == 6
    with pytest.raises(ValueError):
        RunConfig(execution_budget="unlimited")


def test_extended_effective_agent_options_and_outer_cap(tmp_path):
    from tableflow.analysis.agents import orchestrator
    from tableflow.analysis.config import RunConfig
    from tableflow.analysis.routing import apply_execution_budget, plan_analysis
    route = apply_execution_budget(plan_analysis("analyze", [{"category": "tabular"}], execution_mode="standard"), "extended")
    cfg = RunConfig(execution_backend="local", execution_budget="extended", max_turns=40)
    emitter = orchestrator._ProgressEmitter(orchestrator.RunArtifacts(), None)
    options = orchestrator._build_options(cfg, route, emitter, tmp_path)
    assert options.max_turns == 30
    assert emitter.artifacts.runtime_config["sandbox"]["max_calls"] == 6
    cfg.max_turns = 12
    assert orchestrator._build_options(cfg, route, emitter, tmp_path).max_turns == 12
