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


def test_missing_reference_requires_physical_inventory_and_zero_calls(tmp_path):
    import audit_claude_our_formal as auditor
    job = dict(id='task__enhanced', task_id='task', state='preflight_error', phase='preflight', exit_code=1)
    directory = tmp_path / 'spider' / job['id']
    directory.mkdir(parents=True)
    (directory / 'preflight.stdout.log').write_text('Task gold file missing; refusing billable work that cannot be scored.\n')
    save(tmp_path / 'manifest.json', {'benchmarks': {'spider': {'task_ids': ['task']}}})
    gold = tmp_path / 'gold'
    gold.mkdir()
    row = {'instance_id': 'task', 'evaluation': {'parameters': {'gold': 'reference.duckdb'}}}
    (gold / 'spider2_eval.jsonl').write_text(json.dumps(row) + '\n')
    assert auditor.missing_reference_preflight(tmp_path, job, gold_root=gold)
    (gold / 'task').mkdir()
    (gold / 'task/reference.duckdb').write_bytes(b'exists')
    assert not auditor.missing_reference_preflight(tmp_path, job, gold_root=gold)


def test_readonly_429_respects_delay_and_does_not_retry_auth(monkeypatch):
    from types import SimpleNamespace
    import requests
    waits = []
    monkeypatch.setattr(guard.time, 'sleep', waits.append)
    response = SimpleNamespace(status_code=429, headers={'retry-after': '45'})
    results = [requests.HTTPError(response=response), {'total_available': 1}]
    def read():
        value = results.pop(0)
        if isinstance(value, Exception):
            raise value
        return value
    assert guard.quota_read_with_backoff(read, lambda delay: None) == {'total_available': 1}
    assert waits == [45]
    response.status_code = 401
    with pytest.raises(requests.HTTPError):
        guard.quota_read_with_backoff(lambda: (_ for _ in ()).throw(requests.HTTPError(response=response)),
                                     lambda delay: None)
    assert waits == [45]


def test_zero_job_closure_requires_exact_cohort_not_just_empty_queue(tmp_path, monkeypatch):
    save(tmp_path / 'manifest.json', {'spider_pending': 0,
         'benchmarks': {'spider': {'task_ids': ['valid', 'missing']}}})
    save(tmp_path / 'spider_jobs.json', [])
    save(tmp_path / 'retained_spider_valid.json', [{'task_id': 'valid'}])
    save(tmp_path / 'offline_exclusions.json', {})
    monkeypatch.setattr(guard.recovery, 'verify_lock', lambda path: None)
    monkeypatch.setattr(guard.auditor, 'audit', lambda path: None)
    with pytest.raises(ValueError, match='fixed-cohort'):
        guard.close_exhausted(tmp_path)
    save(tmp_path / 'offline_exclusions.json', {'missing': 'Evidenced reference absence'})
    assert guard.close_exhausted(tmp_path)
    report = json.loads((tmp_path / 'spider/progress.json').read_text())
    assert report['noop_closure'] and report['model_calls'] == 0
    assert report['fixed_cohort_coverage'] == {'valid': 1, 'unscored': 1}
