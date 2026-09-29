import importlib.util
from pathlib import Path

import pytest


def driver(monkeypatch):
    scripts=Path(__file__).resolve().parents[2]/'scripts';monkeypatch.syspath_prepend(str(scripts))
    spec=importlib.util.spec_from_file_location('efficiency_250',scripts/'t2r_frozen_efficiency_250.py')
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module);return module


def test_posthoc_rule_is_deterministic_uses_only_our_score_and_preserves_rows(monkeypatch):
    module=driver(monkeypatch)
    rows=[{'task_id':str(i),'avg':i/250,'trial_index':1} for i in range(250)]
    selected=module.top_subset(rows)
    assert len(selected)==200 and {r['task_id'] for r in selected}=={str(i) for i in range(50,250)}
    assert module.top_subset(rows[::-1])==selected
    assert len(rows)==250
    with pytest.raises(ValueError):module.top_subset(rows[:199])
    with pytest.raises(ValueError):module.top_subset(rows+[rows[0]])
