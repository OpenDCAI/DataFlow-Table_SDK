"""A budget stop or a live worker must not be mistaken for a completed round."""

import copy
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / 'experiments'))
import finish_claude_bird_repeats as guard


def states():
    return ({'state': 'controllers_closed', 'children': {'bird': {'exit_code': 0}}},
            {'state': 'completed', 'arms': {'current': {'completed': 300, 'valid': 299, 'infra': 1}},
             'workers': [{'pid': None}]})


def test_finite_exhausted_infrastructure_is_disclosed_not_an_infinite_retry():
    parent, bird = states()
    assert guard.readiness(parent, bird, False) == 'ready'
    assert guard.readiness(parent, bird, True) == 'waiting_for_r2_processes'


@pytest.mark.parametrize('kind', ['budget_stop', 'partial', 'unaccounted', 'worker', 'controller_error'])
def test_unsafe_round_cannot_trigger_a_new_paid_repeat(kind):
    parent, bird = copy.deepcopy(states())
    if kind == 'budget_stop':
        bird['state'] = 'stopped'
    elif kind == 'partial':
        bird['arms']['current']['completed'] = 299
    elif kind == 'unaccounted':
        bird['arms']['current']['infra'] = 0
    elif kind == 'worker':
        bird['workers'][0]['pid'] = 42
    else:
        parent['children']['bird']['exit_code'] = 1
    assert guard.readiness(parent, bird, False) != 'ready'
