"""Offline recovery eligibility and process-tree guard inheritance."""

from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / 'experiments'))
import finish_spider_transport_once as guard
import resume_spider_formal as continuation


def sample():
    cohort = ['right', 'wrong', 'transport', 'agent', 'resource', 'scorer', 'reference', 'watchdog']
    jobs = [{'task_id': task, 'state': 'completed', 'quality_valid': True,
             'score': int(task == 'right')} for task in cohort]
    for job in jobs[2:]:
        job.update(quality_valid=False, error_class='infra_failure')
    jobs[3].update(quality_valid=True, error_class='agent_failure')
    jobs[4]['state'] = 'resource_blocked'
    jobs[5]['scorer_error'] = True
    jobs[6]['state'] = 'preflight_blocked'
    jobs[7]['state'] = 'infra_watchdog'
    summaries = {task: {'record': {'task_id': task, 'error_class': 'infra_failure',
                                  'error': 'evaluation_transport_stopped'}} for task in cohort}
    return cohort, {'state': 'completed', 'workers_active': 0, 'circuit_breaker': [], 'jobs': jobs}, summaries


def test_only_explicit_transport_retry_not_correctness_selection():
    cohort, state, summaries = sample()
    assert guard.retry_tasks(state, cohort, summaries) == ['transport']
    state['jobs'][0]['score'] = 0
    state['jobs'][1]['score'] = 1
    assert guard.retry_tasks(state, cohort, summaries) == ['transport']


@pytest.mark.parametrize('change', ['live', 'circuit', 'missing', 'duplicate', 'running'])
def test_incomplete_or_unsafe_sweep_rejected(change):
    cohort, state, summaries = sample()
    if change == 'live':
        state['workers_active'] = 1
    elif change == 'circuit':
        state['circuit_breaker'] = ['budget']
    elif change == 'missing':
        state['jobs'].pop()
    elif change == 'duplicate':
        state['jobs'][-1] = state['jobs'][0]
    else:
        state['state'] = 'running'
    with pytest.raises(ValueError, match='terminal main sweep'):
        guard.retry_tasks(state, cohort, summaries)


def test_unknown_infra_cause_is_not_automatically_retried():
    cohort, state, summaries = sample()
    summaries['transport']['record']['error'] = 'Unknown infrastructure problem'
    assert guard.retry_tasks(state, cohort, summaries) == []


def test_memory_limit_is_inherited_without_changing_parent_environment(monkeypatch):
    monkeypatch.setenv('TABLEFLOW_TRIAL_MEMORY_LIMIT_MIB', '0')
    env = continuation.worker_environment({'trial_memory_limit_mib': 8192}, 'spider')
    assert env['TABLEFLOW_TRIAL_MEMORY_LIMIT_MIB'] == '8192'
    assert continuation.os.environ['TABLEFLOW_TRIAL_MEMORY_LIMIT_MIB'] == '0'


def test_active_controller_rejected_before_any_quota_or_model_call(tmp_path, monkeypatch):
    monkeypatch.setattr(continuation.formal, 'read', lambda path: {'state': 'running'})
    monkeypatch.setattr(continuation.formal.common, 'credentials',
                        lambda: pytest.fail('No credential/network setup before closure'))
    with pytest.raises(ValueError, match='must be closed'):
        continuation.prepare(tmp_path / 'new', tmp_path / 'old')
    assert not (tmp_path / 'new').exists()


def test_live_owner_rejected_even_with_closed_metadata(tmp_path, monkeypatch):
    def read(path):
        return {'state': 'controllers_closed'} if path.name == 'progress.json' else {'pid': 42}
    monkeypatch.setattr(continuation.formal, 'read', read)
    monkeypatch.setattr(guard.process_check, 'process_alive', lambda pid: True)
    monkeypatch.setattr(continuation.formal.common, 'credentials',
                        lambda: pytest.fail('No credential/network setup while owner is alive'))
    with pytest.raises(ValueError, match='owner is still alive'):
        continuation.prepare(tmp_path / 'new', tmp_path / 'old')


@pytest.mark.parametrize('value', [-1, '8192', True])
def test_invalid_memory_guard_fails_closed(value):
    with pytest.raises(ValueError, match='memory limit'):
        continuation.worker_environment({'trial_memory_limit_mib': value}, 'spider')
