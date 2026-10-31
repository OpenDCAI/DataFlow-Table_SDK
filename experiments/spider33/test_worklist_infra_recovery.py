import pytest

from run_worklist_infra_recovery import merge


def base():
    return {'jobs': [{'task_id': str(index), 'state': 'completed', 'error_class': None, 'score': 0, 'submitted': 1}
                     for index in range(62)]}


def test_recovery_replaces_only_unknown_and_keeps_fixed62():
    original = base()
    original['jobs'][0]['state'] = 'interrupted_unscored'
    report = merge(original, {'jobs': [{'task_id': '0', 'state': 'completed', 'error_class': None,
        'score': 1, 'submitted': 1}]}, ['0'])
    assert report['valid_outcomes'] == 62 and report['official_correct'] == 1
    assert report['fixed_denominator'] == 62 and not report['historical_answers_merged']
    assert original['jobs'][0]['state'] == 'interrupted_unscored'


def test_valid_wrong_answer_cannot_be_overwritten():
    with pytest.raises(ValueError, match='Never overwrite'):
        merge(base(), {'jobs': [{'task_id': '0', 'state': 'completed', 'score': 1}]}, ['0'])


def test_unstarted_or_failed_recovery_is_not_a_new_valid_outcome():
    original = base()
    original['jobs'][0]['state'] = 'interrupted_unscored'
    for state in ('queued', 'running', 'infra_watchdog'):
        report = merge(original, {'jobs': [{'task_id': '0', 'state': state}]}, ['0'])
        assert report['valid_outcomes'] == 61 and report['pending_or_unscored'] == 1


@pytest.mark.parametrize('state', ['infra_watchdog', 'preflight_blocked', 'queued'])
def test_approval_does_not_include_timeouts_scoring_failures_or_pending_work(state):
    original = base()
    original['jobs'][0]['state'] = state
    with pytest.raises(ValueError, match='Only approved infrastructure'):
        merge(original, {'jobs': [{'task_id': '0', 'state': 'completed', 'score': 1}]}, ['0'])
