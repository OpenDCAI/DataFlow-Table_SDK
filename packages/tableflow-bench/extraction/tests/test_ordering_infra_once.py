from pathlib import Path

import pytest


@pytest.fixture
def recovery(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[4] / 'experiments/spider33'))
    import recover_ordering_infra_once
    return recover_ordering_infra_once


def test_no_valid_wrong_or_twenty_step_agent_failure_is_eligible(recovery):
    assert not recovery.eligible({'valid_outcome': True, 'state': 'completed', 'score': 0,
        'audit_reason': 'official_completed_outcome', 'error_class': 'agent_failure'})
    assert not recovery.eligible({'valid_outcome': False, 'state': 'completed',
        'audit_reason': 'unverified_or_exceeded_model_request_cap'})
    assert not recovery.eligible({'valid_outcome': False, 'state': 'completed',
        'audit_reason': 'infra_or_scorer_error', 'scorer_error': True})
    assert recovery.eligible({'valid_outcome': False, 'state': 'completed',
        'audit_reason': 'explicit_local_resource_or_dependency_failure'})
    assert recovery.eligible({'valid_outcome': False, 'state': 'completed',
        'audit_reason': 'infra_or_scorer_error', 'error_class': 'infra_failure'})


def test_merge_preserves_valid_wrong_and_accepts_recovered_wrong_without_cherry_pick(recovery, monkeypatch):
    base = {'jobs': [{'id': f't{i}__enhanced', 'task_id': f't{i}', 'valid_outcome': True,
                     'state': 'completed', 'score': 0, 'submitted': 1, 'audit_reason': 'official_completed_outcome',
                     'segment': 'original'} for i in range(62)]}
    base['jobs'][0].update(valid_outcome=False, state='worker_error', audit_reason='not_completed')
    selected = [{'task_id': 't0', 'profile': 'enhanced'}]
    def read(path):
        return selected if path.name == 'jobs.json' else {'jobs': base['jobs']}
    monkeypatch.setattr(recovery.prep, 'read', read)
    monkeypatch.setattr(recovery.audit, 'audit_job', lambda row, output: dict(row, valid_outcome=True, submitted=1))
    current = {'jobs': [{'id': 't0__enhanced', 'task_id': 't0', 'state': 'completed', 'score': 0}],
               'state': 'completed', 'workers_active': 0}
    result = recovery.merged_report(base, current)
    assert result['valid_outcomes'] == 62 and result['official_correct'] == 0
    base['jobs'][0]['valid_outcome'] = True
    with pytest.raises(ValueError, match='Never replace'):
        recovery.merged_report(base, current)
