import importlib.util
from pathlib import Path

import pytest


def probe(monkeypatch):
    scripts = Path(__file__).resolve().parents[2] / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    spec = importlib.util.spec_from_file_location("full_probe", scripts / "dabench_full_probe.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_pairs_require_exact_coverage_without_duplicates_or_invalid_trials(monkeypatch):
    module = probe(monkeypatch)
    rows = [{"task_id": str(t), "trial_index": 1} for t in (1, 2)]
    module.validate_pairs(rows, [1, 2], [1])
    for bad in (rows[:1], rows + rows[:1], rows + [{"task_id": "3", "trial_index": 1}],
                [rows[0], {**rows[1], "valid_trial": False}]):
        with pytest.raises(ValueError):
            module.validate_pairs(bad, [1, 2], [1])


def test_unscorable_stays_in_coverage_time_and_cost_but_not_accuracy(monkeypatch):
    module = probe(monkeypatch)
    rows = [
        {"task_id": "1", "trial_index": 1, "exact_match": 1, "answer_accuracy": 1,
         "duration_ms": 1000, "cost_usd": 0.1, "score_status": "scored"},
        {"task_id": "2", "trial_index": 1, "exact_match": None, "answer_accuracy": None,
         "duration_ms": 3000, "cost_usd": 0.3, "score_status": "unscorable_label"},
    ]
    stats = module.metrics(rows)
    assert stats["tasks"] == 2 and stats["scorable_trials"] == 1
    assert stats["accuracy"] == 1 and stats["unscorable_trials"] == 1
    assert stats["mean_cost_usd_estimate"] == pytest.approx(0.2)
    assert stats["latency_ms_mean"] == 2000
