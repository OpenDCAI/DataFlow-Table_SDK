import tempfile
from pathlib import Path

import pytest

import resume_worklist_unstarted as resume


def test_never_retry_interrupted_or_completed_jobs():
    with tempfile.TemporaryDirectory() as directory:
        rows = [{'id': 'a__enhanced', 'task_id': 'a', 'profile': 'enhanced', 'state': 'queued'},
                {'id': 'b__enhanced', 'task_id': 'b', 'profile': 'enhanced', 'state': 'running'},
                {'id': 'c__enhanced', 'task_id': 'c', 'profile': 'enhanced', 'state': 'completed'}]
        assert resume.select_unstarted({'jobs': rows}, Path(directory)) == [{'task_id': 'a', 'profile': 'enhanced'}]


@pytest.mark.parametrize('evidence', ['pid', 'started_utc', 'summary', 'attempt', 'usage'])
def test_queued_label_cannot_hide_prior_execution(evidence, tmp_path):
    job = {'id': 'a__enhanced', 'task_id': 'a', 'profile': 'enhanced', 'state': 'queued'}
    if evidence in {'pid', 'started_utc'}:
        job[evidence] = 123
    else:
        relative = {'summary': 'summary.json', 'attempt': 'attempt-starts/a.jsonl',
                    'usage': 'usage-ledger/a.jsonl'}[evidence]
        file = tmp_path / job['id'] / 'trial' / relative
        file.parent.mkdir(parents=True, exist_ok=True)
        file.touch()
    with pytest.raises(ValueError, match='prior paid start'):
        resume.select_unstarted({'jobs': [job]}, tmp_path)


def test_budget_floor_retains_original_account_baseline(tmp_path):
    flags = ['--output', 'old', '--job-selection-json', 'old', '--preflight-proof-lock-json', 'old',
             '--minimum-remaining-quota', '25000000', '--workers', '4', '--max-model-steps', '20']
    result = resume.continuation_command(tmp_path, {'argv_without_credentials': flags,
        'initial_quota_floor': 86101882})
    assert result[result.index('--minimum-remaining-quota') + 1] == '86101882'
    assert result[result.index('--workers') + 1] == '4'
    assert result[result.index('--max-model-steps') + 1] == '20'


def test_transient_monitor_lock_does_not_kill_paid_trials(tmp_path):
    from unittest.mock import Mock
    guard = Mock(side_effect=[PermissionError('sharing violation'), json_error(), ['budget-stop']])
    sleep = Mock()
    assert resume.poll_spend_guard(tmp_path, guard=guard, sleep=sleep) == ['budget-stop']
    assert guard.call_count == 3
    assert sleep.call_count == 2


def json_error():
    import json
    return json.JSONDecodeError('replacing snapshot', '', 0)


def test_persistent_monitor_failure_still_fails_closed(tmp_path):
    from unittest.mock import Mock
    guard = Mock(side_effect=PermissionError('persistent'))
    with pytest.raises(RuntimeError, match='spending guard'):
        resume.poll_spend_guard(tmp_path, guard=guard, sleep=Mock(), attempts=3)
    assert guard.call_count == 3
