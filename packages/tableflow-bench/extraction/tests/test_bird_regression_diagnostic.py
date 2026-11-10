"""A regression diagnostic must reconcile losses and gains without guessing causes."""

import copy
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / 'experiments'))
import analyze_bird_regression as diagnostic


def sample():
    row = {'phase1_passed': False, 'phase2_passed': False, 'error_class': None,
           'metadata': {'actual_model_calls': 7, 'model_step_limit': 20},
           'actions': [{'action': 'submit_sql', 'arguments': {'sql': 'PRIVATE_SQL'}}]}
    old = {str(i): copy.deepcopy(row) for i in range(300)}
    new = copy.deepcopy(old)
    old['0']['phase1_passed'] = old['0']['phase2_passed'] = True
    old['1']['phase1_passed'] = True
    new['2']['phase1_passed'] = True
    return old, new


def test_accounting_reconciles_without_claiming_step_cap_or_exposing_sql():
    result = diagnostic.summarize(*sample())
    phase = result['phase1_passed']
    assert (phase['old_passed'], phase['new_passed'], phase['lost'], phase['gained']) == (2, 1, 2, 1)
    assert phase['lost_terminal_categories'] == {'submitted_but_phase_not_passed': 2}
    assert result['phase2_passed']['lost_new_phase1_not_passed'] == 1
    assert 'PRIVATE_SQL' not in str(result)


@pytest.mark.parametrize('change', ['infra', 'different_cohort', 'step_cap', 'gained_step_cap'])
def test_unmatched_or_invalid_observations_fail_closed(change):
    old, new = sample()
    if change == 'infra':
        new['0']['error_class'] = 'infra_failure'
    elif change == 'different_cohort':
        new['outside'] = new.pop('0')
    elif change == 'step_cap':
        new['0']['metadata']['model_step_limit'] = 30
    else:
        new['2']['metadata']['model_step_limit'] = 30
    with pytest.raises(ValueError):
        diagnostic.summarize(old, new)
