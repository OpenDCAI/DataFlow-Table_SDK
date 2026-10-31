from unittest.mock import patch

import pytest

import recover_worklist_offline as recovery


def test_only_closed_offline_timeout_can_be_rechecked(tmp_path):
    progress = {'state': 'completed', 'workers_active': 0, 'jobs': [
        {'id': 'task__enhanced', 'state': 'preflight_blocked', 'exit_code': 0}]}
    proof = {'model_calls': 0, 'gold_self_match': {'success': False, 'error': 'official_gold_self_match_timeout'}}
    with patch.object(recovery.preparation, 'read', side_effect=[progress, proof]):
        _, jobs = recovery.eligible_jobs(tmp_path)
    assert len(jobs) == 1
    proof['gold_self_match']['error'] = 'different_failure'
    with patch.object(recovery.preparation, 'read', side_effect=[progress, proof]), pytest.raises(ValueError):
        recovery.eligible_jobs(tmp_path)


def test_recovery_never_overlaps_original_workers(tmp_path):
    with patch.object(recovery.preparation, 'read', return_value={'state': 'running', 'workers_active': 4}), \
            pytest.raises(ValueError, match='Wait for the original'):
        recovery.eligible_jobs(tmp_path)


@pytest.mark.parametrize('marker', ['paid_launch.json', 'paid_controller', 'offline_recheck'])
def test_no_paid_retry_or_repeat_recheck(tmp_path, monkeypatch, marker):
    monkeypatch.setattr(recovery.preparation, 'ROOT', tmp_path)
    output = tmp_path / 'runs/prepared'
    output.mkdir(parents=True)
    if marker.endswith('.json'):
        (output / marker).write_text('{}')
    else:
        (output / marker).mkdir()
    with patch.object(recovery.subprocess, 'run', side_effect=AssertionError('No launch')), \
            pytest.raises(ValueError, match='Fresh owned offline-only'):
        recovery.recover(output)
