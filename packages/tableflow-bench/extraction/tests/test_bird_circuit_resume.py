from copy import deepcopy
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / 'experiments/bird_interact'))
from resume_stopped_comparison import validate_resume


def inputs():
    return ({'task_ids': ['task-' + str(i) for i in range(300)],
             'opening_quota': {'available_units': 75000000}, 'observed_stop_usd': 100, 'reserve_usd': 20},
            {'state': 'stopped'}, {'reason': 'three_consecutive_infrastructure_failures'},
            {'unclosed': 0, 'duplicate_ids': 0, 'unknown_usage': 13},
            {'available_units': 72500000, 'available_usd': 145})


def test_recovery_preserves_limits_and_unknown_usage():
    values = inputs()
    original = deepcopy(values)
    validate_resume(*values)
    assert values == original


@pytest.mark.parametrize('reason', ['provider_auth_or_quota', 'unknown_billed_usage', 'account_spend_or_reserve_guard'])
def test_recovery_cannot_clear_other_circuit_reasons(reason):
    values = list(inputs())
    values[2] = {'reason': reason}
    with pytest.raises(ValueError, match='Only a terminal infrastructure'):
        validate_resume(*values)


@pytest.mark.parametrize('field', ['unclosed', 'duplicate_ids'])
def test_journal_must_be_closed_before_resume(field):
    values = list(inputs())
    values[3][field] = 1
    with pytest.raises(ValueError, match='unique terminal'):
        validate_resume(*values)


def test_no_original_spending_allowance_reset():
    values = list(inputs())
    values[4] = {'available_units': 20000000, 'available_usd': 40}
    with pytest.raises(ValueError, match='no allowance reset'):
        validate_resume(*values)


def test_reserve_cannot_be_crossed_by_resume():
    values = list(inputs())
    values[0]['opening_quota']['available_units'] = 15000000
    values[4] = {'available_units': 10000000, 'available_usd': 20}
    with pytest.raises(ValueError, match='reserve reached'):
        validate_resume(*values)


def test_partial_scope_or_live_state_is_not_admitted():
    values = list(inputs())
    values[0]['task_ids'] = values[0]['task_ids'][:31]
    with pytest.raises(ValueError, match='fixed300'):
        validate_resume(*values)
    values = list(inputs())
    values[1]['state'] = 'running'
    with pytest.raises(ValueError, match='terminal'):
        validate_resume(*values)
