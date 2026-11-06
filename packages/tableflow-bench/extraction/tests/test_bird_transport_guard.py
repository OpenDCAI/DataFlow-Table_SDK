"""A transport observer must not become an unlimited paid retry controller."""

import copy
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / 'experiments'))
import guard_bird_transport_recovery as guard


def sample():
    return dict(parent={'state': 'controllers_closed', 'children': {'bird': {'exit_code': 0}}},
                bird={'state': 'stopped', 'arms': {'current': {'completed': 13, 'valid': 7, 'infra': 6}},
                      'workers': [{'pid': None}], 'accounting': {'unclosed': 0, 'duplicate_ids': 0}},
                live=False, root_stop=None,
                bird_stop={'reason': 'three_consecutive_infrastructure_failures'}, retained=0,
                receipts=[{'http_status': 502, 'error_type': None, 'usage_known': False,
                           'requested_model': 'claude-sonnet-5'}])


def test_recognized_502_after_valid_progress_can_recover():
    assert guard.decision(**sample()) == 'recover_transport'


def test_observation_of_an_actual_live_owner_never_starts_another_queue():
    values = sample()
    values['live'] = True
    assert guard.decision(**values) == 'observing_live_owner'


@pytest.mark.parametrize('status,error', [(None, 'ReadTimeout'), (200, 'ChunkedEncodingError'),
                                         (503, None), (504, None)])
def test_recognized_transport_receipts(status, error):
    values = sample()
    values['receipts'][0].update(http_status=status, error_type=error)
    assert guard.decision(**values) == 'recover_transport'


@pytest.mark.parametrize('status,error', [(401, None), (402, None), (403, None),
                                         (400, None), (500, None), (200, None),
                                         (200, 'invalid_token'), (None, 'ValueError')])
def test_auth_quota_unknown_usage_and_other_failures_are_not_auto_retried(status, error):
    values = sample()
    values['receipts'][0].update(http_status=status, error_type=error)
    assert guard.decision(**values) == 'needs_provider_or_runtime_review'


@pytest.mark.parametrize('reason', ['original_shared_budget_or_reserve', 'quota_unverified',
                                   'provider_auth_or_quota', 'unknown_billed_usage'])
def test_root_stops_are_never_bypassed(reason):
    values = sample()
    values['root_stop'] = {'reason': reason}
    assert guard.decision(**values) == 'needs_budget_or_authorization_review'


@pytest.mark.parametrize('change', ['no_progress', 'unclosed', 'duplicate', 'wrong_model',
                                   'worker_slot', 'no_evidence', 'startup_failed', 'controller_error'])
def test_fail_closed_without_sufficient_clean_progress(change):
    values = copy.deepcopy(sample())
    if change == 'no_progress':
        values['retained'] = 7
    elif change == 'unclosed':
        values['bird']['accounting']['unclosed'] = 1
    elif change == 'duplicate':
        values['bird']['accounting']['duplicate_ids'] = 1
    elif change == 'wrong_model':
        values['receipts'][0]['requested_model'] = 'gpt-5.6-terra'
    elif change == 'worker_slot':
        values['bird']['workers'][0]['pid'] = 42
    elif change == 'no_evidence':
        values['receipts'] = []
    elif change == 'startup_failed':
        values['bird_stop']['reason'] = 'initial_pair_failed_preflight'
    else:
        values['parent']['children']['bird']['exit_code'] = 1
    assert guard.decision(**values) != 'recover_transport'


def test_completed_sweep_ends_guard_even_if_some_infra_remains_disclosed():
    values = sample()
    values['bird'].update(state='completed')
    values['bird']['arms']['current'].update(completed=300, valid=299, infra=1)
    assert guard.decision(**values) == 'closed_sweep'


@pytest.mark.parametrize('maximum,used', [(4, 1), (3, 4), (2, -1), (-1, 0)])
def test_round_recovery_cap_cannot_be_expanded(maximum, used):
    with pytest.raises(ValueError):
        guard.limits(maximum, used)


def test_manual_recovery_counts_toward_three_segment_cap():
    guard.limits(3, 1)
    guard.limits(3, 3)
