import importlib.util
from pathlib import Path

import pytest


def module(monkeypatch):
    scripts = Path(__file__).resolve().parents[2] / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    spec = importlib.util.spec_from_file_location("scope_new_sample", scripts / "t2r_scope_new_sample.py")
    value = importlib.util.module_from_spec(spec); spec.loader.exec_module(value)
    return value


def test_new_sample_is_disjoint_language_proportional_and_stable(monkeypatch):
    mod = module(monkeypatch)
    tasks = [{"language": lang, "index": i, "question": "test"} for lang, n in (("zh", 203), ("en", 97)) for i in range(n)]
    excluded = {f"zh-{i}" for i in range(24)} | {f"en-{i}" for i in range(26)}
    selected, pool = mod.select_new_tasks(tasks, excluded)
    assert pool == 250 and len(selected) == 50
    assert sum(t["language"] == "zh" for t in selected) == 36
    assert sum(t["language"] == "en" for t in selected) == 14
    assert not {mod._task_id(t, "t2rbench") for t in selected} & excluded
    assert mod.select_new_tasks(tasks[::-1], excluded)[0] == selected


def test_new_sample_rejects_duplicate_ids_or_too_few_tasks(monkeypatch):
    mod = module(monkeypatch)
    tasks = [{"language": "en", "index": 1}]
    with pytest.raises(ValueError, match="not enough"):
        mod.select_new_tasks(tasks, set())
    with pytest.raises(ValueError, match="duplicate"):
        mod.select_new_tasks(tasks * 2, set(), size=1)


def test_low_score_sample_excludes_previous_uses_three_trial_means_and_fixed_order(monkeypatch):
    mod = module(monkeypatch)
    tasks = [{"language": "en", "index": i} for i in range(6)]
    rows = [{"task_id": f"en-{i}", "trial_index": trial, "avg": score}
            for i, score in enumerate((0.1, 0.2, 0.65, 0.69, 0.7, 0.95)) for trial in (1, 2, 3)]
    selected, eligible, scores = mod.select_low_new_tasks(tasks, {"en-0"}, rows, 0.7, size=3)
    assert eligible == 3 and set(scores) == {"en-1", "en-2", "en-3"}
    assert mod.select_low_new_tasks(tasks[::-1], {"en-0"}, rows[::-1], 0.7, size=3)[0] == selected
    with pytest.raises(ValueError, match="only 3"):
        mod.select_low_new_tasks(tasks, {"en-0"}, rows, 0.7, size=4)
    rows[3]["valid_trial"] = False
    with pytest.raises(ValueError, match="valid finite"):
        mod.select_low_new_tasks(tasks, {"en-0"}, rows, 0.7, size=3)
