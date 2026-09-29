import importlib.util
from pathlib import Path

import pytest


def driver():
    path=Path(__file__).resolve().parents[2]/'scripts/dabench_frozen_efficiency.py'
    spec=importlib.util.spec_from_file_location('frozen_efficiency',path)
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    return module


def test_validate_pairs_rejects_invalid_reuse():
    module=driver()
    rows=[{'task_id':'1','trial_index':1},{'task_id':'2','trial_index':1}]
    module.validate_pairs(rows,['1','2'],[1])
    for bad in (rows[:1],rows+rows[:1],[rows[0],{**rows[1],'valid_trial':False}]):
        with pytest.raises(ValueError):module.validate_pairs(bad,['1','2'],[1])


def test_strict_rows_does_not_ignore_malformed_completed_results(tmp_path):
    path=tmp_path/'data.jsonl';path.write_text('{"task_id":"1"}\nnot JSON\n')
    with pytest.raises(ValueError):driver().strict_rows(path)
