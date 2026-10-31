import pytest

from plan_worklist_infra_recovery import eligibility


@pytest.mark.parametrize('score', [0, 1])
def test_valid_results_never_enter_recovery(score):
    assert not eligibility({'state': 'completed', 'score': score, 'error_class': None}, ['summary'], [])[0]
    assert not eligibility({'state': 'completed', 'score': score, 'error_class': 'agent_failure'}, ['summary'], [])[0]


def test_external_interruption_requires_absence_of_terminal_result():
    assert eligibility({'state': 'interrupted_unscored'}, [], [])[0]
    assert not eligibility({'state': 'interrupted_unscored'}, ['late-summary'], [])[0]


def test_explicit_504_can_be_recovered_once_but_quota_and_watchdog_cannot():
    job = {'state': 'completed', 'error_class': 'infra_failure'}
    assert eligibility(job, ['summary'], [{'http_status': 504}])[0]
    assert not eligibility(job, ['summary'], [{'http_status': 504}, {'http_status': 401}])[0]
    assert not eligibility(job, ['summary'], [{'http_status': 200, 'usage_known': False}])[0]
    assert not eligibility({'state': 'infra_watchdog'}, [], [])[0]
    assert not eligibility({'state': 'preflight_blocked'}, [], [])[0]
