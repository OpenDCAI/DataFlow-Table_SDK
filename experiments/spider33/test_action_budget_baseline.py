import json

import pytest

from audit_action_budget import inspect_trial


def test_zero_request_baseline_is_not_marked_budget_exhausted(tmp_path):
    summary = {'task_id': 'demo', 'profile': 'enhanced', 'request_budget': {'used': 0, 'limit': 0},
               'record': {'metadata': {'pipeline': 'provided_input_database_reuse_baseline'}},
               'score': {'correct': 1, 'rows': []}}
    file = tmp_path / 'summary.json'
    file.write_text(json.dumps(summary))
    result = inspect_trial(file)
    assert result['no_model_baseline'] and not result['budget_exhausted']
    assert result['outer_decisions'] == 0 and result['decision_log_sha256'] is None


def test_missing_nonbaseline_log_is_not_silently_ignored(tmp_path):
    summary = {'record': {'metadata': {}}}
    file = tmp_path / 'summary.json'
    file.write_text(json.dumps(summary))
    with pytest.raises(ValueError, match='missing its decision evidence'):
        inspect_trial(file)
