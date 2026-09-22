import importlib.util
from pathlib import Path

import pytest


def module(monkeypatch):
    scripts = Path(__file__).resolve().parents[2] / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    spec = importlib.util.spec_from_file_location("t2r_probe", scripts / "t2r_recovery_probe.py")
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    return probe


def test_low_score_selection_is_frozen_and_not_binary_correctness(monkeypatch):
    probe = module(monkeypatch)
    rows = [{"task_id": f"en-{i}", "trial_index": t, "avg": score, "valid_trial": True}
            for i, score in enumerate((0.0, 0.4, 0.59, 0.6, 0.9)) for t in (1, 2, 3)]
    selected, count = probe.select_low_scores(rows, size=3)
    assert count == 3 and set(selected) == {"en-0", "en-1", "en-2"}
    assert probe.select_low_scores(rows[::-1], size=3)[0] == selected
    rows[0]["valid_trial"] = False
    with pytest.raises(ValueError):
        probe.select_low_scores(rows, size=3)


def test_t2r_metrics_keep_valid_failures_as_zero_and_cost(monkeypatch):
    probe = module(monkeypatch)
    rows = [{"task_id": "en-1", "trial_index": 1, "avg": 0.6, "cost_usd": 0.2, "duration_ms": 1000},
            {"task_id": "en-2", "trial_index": 1, "avg": 0, "cost_usd": 0.1, "duration_ms": 2000, "failure_type": "needs_input"}]
    result = probe.metrics(rows)
    assert result["avg"] == 0.3 and result["completion_rate"] == 0.5
    assert result["mean_cost_usd_estimate"] == pytest.approx(0.15)
    assert result["accuracy"] is None and result["latency_ms_mean"] == 1000
