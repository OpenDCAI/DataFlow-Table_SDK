import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / 'experiments'))
import continue_known_spider_runtime_blocks as guard


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding='utf-8')


def test_only_known_observed_runtime_crash_is_eligible(tmp_path):
    job = dict(id='task__enhanced', task_id='task', state='worker_error')
    save(tmp_path / 'spider/progress.json', dict(state='circuit_stopped', jobs=[job],
         circuit_breaker=[dict(reason='worker_error', job=job['id'])]))
    log = tmp_path / 'spider' / job['id'] / 'trial.stdout.log'
    log.parent.mkdir()
    log.write_text("output_contract.py\nAttributeError: 'Scope' object has no attribute 'set_operation_scopes'")
    assert guard.eligible(tmp_path)
    save(tmp_path / 'dispatch-stop.json', {'reason': 'budget'})
    assert not guard.eligible(tmp_path)


def test_other_worker_errors_are_not_retried(tmp_path):
    save(tmp_path / 'spider/progress.json', dict(state='circuit_stopped',
         jobs=[dict(id='task__enhanced', task_id='task', state='worker_error')],
         circuit_breaker=[dict(reason='worker_error', job='task__enhanced')]))
    assert not guard.eligible(tmp_path)


def test_sequence_prelaunch_guard_keeps_budget(monkeypatch, tmp_path):
    save(tmp_path / 'manifest.json', dict(opening_quota={'total_used': 100}, observed_stop_usd=350, reserve_usd=20))
    monkeypatch.setattr(guard.formal.common, 'credentials', lambda: None)
    monkeypatch.setattr(guard.formal, 'query_quota', lambda: dict(total_available=50000000, total_used=100+350*500000))
    with pytest.raises(ValueError, match='allowance'):
        guard.launch(tmp_path, tmp_path)


def test_readout_does_not_inherit_legacy_crashes_as_reference_blocks(tmp_path):
    import audit_claude_our_formal as auditor
    job = dict(id='task__enhanced', task_id='task', exit_code=1)
    directory = tmp_path / 'spider' / job['id']
    directory.mkdir(parents=True)
    (directory / 'preflight.stdout.log').write_text('ValueError: Owned trial directory required.')
    assert auditor.legacy_ownership_crash(tmp_path, job)
    (directory / 'requests.jsonl').write_text('{"event":"start"}\n')
    assert not auditor.legacy_ownership_crash(tmp_path, job)
