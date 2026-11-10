import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests


ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / 'experiments/bird_sql'))
SPEC = importlib.util.spec_from_file_location('bird_sql_controller', ROOT / 'experiments/bird_sql/run_pair.py')
controller = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(controller)


def setup_quota(monkeypatch, tmp_path):
    monkeypatch.setattr(controller, 'OUTPUT', tmp_path)
    monkeypatch.setenv('BIRD_API_BASE', 'https://offline.invalid')
    monkeypatch.setenv('BIRD_API_KEY', 'not-a-real-key')
    sleep = Mock()
    monkeypatch.setattr(controller.time, 'sleep', sleep)
    return sleep


def rate_error():
    response = requests.Response()
    response.status_code = 429
    return requests.HTTPError('private response must not be logged', response=response)


def test_quota_backoff_does_not_retry_models(monkeypatch, tmp_path):
    sleep = setup_quota(monkeypatch, tmp_path)
    value = {'total_available': 30000000, 'total_granted': 50000000}
    reader = Mock(side_effect=[rate_error(), rate_error(), value])
    assert controller.guarded_quota(SimpleNamespace(quota_snapshot=reader)) == value
    assert reader.call_count == 3
    assert [call.args for call in sleep.call_args_list] == [(120,), (120,)]
    error = json.loads((tmp_path / 'quota_last_error.json').read_text())
    assert error['http_status'] == 429 and not error['model_retry']
    assert 'private response' not in (tmp_path / 'quota_last_error.json').read_text()


def test_final_quota_failure_returns_none_without_losing_state(monkeypatch, tmp_path):
    sleep = setup_quota(monkeypatch, tmp_path)
    reader = Mock(side_effect=rate_error())
    assert controller.guarded_quota(SimpleNamespace(quota_snapshot=reader), attempts=1) is None
    sleep.assert_not_called()
    assert (tmp_path / 'quota_last_error.json').exists()


def test_recovery_never_retries_unfinished_requests(monkeypatch, tmp_path):
    monkeypatch.setattr(controller, 'OUTPUT', tmp_path)
    plan = {'jobs': [('current', 1)]}
    controller.save(tmp_path / 'continuation_progress.json', {'active_jobs': [], 'finished': []})
    controller.save(tmp_path / 'trials/current/1/record.json', {'question_id': 1})
    with pytest.raises(ValueError, match='started task'):
        controller.recover_finished(plan)


def test_recovery_accepts_closed_results_but_rejects_changed_record(monkeypatch, tmp_path):
    monkeypatch.setattr(controller, 'OUTPUT', tmp_path)
    row = {'question_id': 1, 'score': {'ex': 0}}
    finished = [{'arm': 'current', 'question_id': 1, 'returncode': 0, 'record': row}]
    controller.save(tmp_path / 'continuation_progress.json', {'active_jobs': [], 'finished': finished})
    path = tmp_path / 'trials/current/1/record.json'
    controller.save(path, row)
    assert controller.recover_finished({'jobs': [('current', 1)]}) == finished
    controller.save(path, {'question_id': 1, 'score': {'ex': 1}})
    with pytest.raises(ValueError, match='outcome'):
        controller.recover_finished({'jobs': [('current', 1)]})


def test_checkpoint_save_is_atomic(tmp_path):
    path = tmp_path / 'progress.json'
    controller.save(path, {'state': 'running'})
    controller.save(path, {'state': 'completed'})
    assert json.loads(path.read_text()) == {'state': 'completed'}
    assert not path.with_name(path.name + '.tmp').exists()


def test_recovery_keeps_timeout_identity_without_retry(monkeypatch, tmp_path):
    monkeypatch.setattr(controller, 'OUTPUT', tmp_path)
    finished = [{'arm': 'current', 'question_id': 1, 'returncode': 1, 'record': {}}]
    controller.save(tmp_path / 'recovery01_paid_launch.json', {})
    controller.save(tmp_path / 'recovery01_closed.json', {'state': 'stopped', 'finished': finished})
    folder = tmp_path / 'trials/current/1'
    for name, event in [('attempt-starts', {'attempt_id': 'a'}),
                        ('usage-ledger', {'attempt_id': 'a', 'usage_known': False, 'http_status': None})]:
        path = folder / name / 'worker.jsonl'
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(event) + '\n')
    assert controller.recovery_prefix() == 'recovery02_'
    assert controller.recover_finished({'jobs': [('current', 1), ('current', 2)]}) == finished


def test_never_duplicate_an_unclosed_recovery(monkeypatch, tmp_path):
    monkeypatch.setattr(controller, 'OUTPUT', tmp_path)
    controller.save(tmp_path / 'recovery01_paid_launch.json', {})
    with pytest.raises(ValueError, match='not closed'):
        controller.recovery_prefix()
