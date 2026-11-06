"""Foreign model work must not reset or inflate a model's authorized spending."""

import copy
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / 'experiments'))
from eval_model_windows import project, usd_units


def inputs():
    origin = {'total_used': 226826450, 'total_available': 173173550}
    # Synthetic foreign closing value, not a real DeepSeek campaign closure.
    current = {'total_used': 300000000, 'total_available': 100000000}
    windows = [{'model': 'deepseek-v4-flash', 'closed': True, 'exclusive': True,
                'opening_quota': {'total_used': 245958748},
                'closing_quota': {'total_used': 300000000}}]
    return 'gpt-5.6-terra', origin, current, windows


def test_existing_gpt_cost_is_carried_without_charging_it_deepseek_work():
    result = project(*inputs())
    assert result['model_debit_units'] == usd_units('38.264596')
    assert result['remaining_model_allowance_units'] == usd_units('311.735404')
    assert result['authorized_model_stop_units'] == usd_units(350)
    assert result['original_opening_total_used'] == 226826450
    assert not result['must_stop_dispatch']


def test_resumed_spending_is_added_to_the_prior_model_debit():
    args = list(inputs())
    args[2] = {**args[2], 'total_used': 305000000, 'total_available': 95000000}
    result = project(*args)
    assert result['model_debit_units'] == usd_units('48.264596')


def test_topup_changes_no_cost_and_exact_budget_boundary_stops():
    args = list(inputs())
    first = project(*args)
    args[2] = {'total_used': first['equivalent_raw_stop_total_used'],
               'total_available': usd_units(500)}
    result = project(*args)
    assert result['model_debit_units'] == usd_units(350)
    assert result['remaining_model_allowance_units'] == 0 and result['must_stop_dispatch']


def test_physical_balance_protection_is_never_offset_by_foreign_cost():
    args = list(inputs())
    args[2] = {**args[2], 'total_available': usd_units(20)}
    assert project(*args)['must_stop_dispatch']


@pytest.mark.parametrize('change', ['open', 'not_exclusive', 'same_model', 'before_origin',
    'after_current', 'reversed', 'duplicate', 'overlap', 'counter_reset', 'missing_counter'])
def test_uncertain_or_overlapping_exclusions_fail_closed(change):
    args = list(copy.deepcopy(inputs()))
    window = args[3][0]
    if change == 'open': window['closed'] = False
    elif change == 'not_exclusive': window['exclusive'] = False
    elif change == 'same_model': window['model'] = args[0]
    elif change == 'before_origin': window['opening_quota']['total_used'] = 1
    elif change == 'after_current': window['closing_quota']['total_used'] += 1
    elif change == 'reversed': window['opening_quota']['total_used'] = 310000000
    elif change == 'duplicate': args[3].append(copy.deepcopy(window))
    elif change == 'overlap':
        second = copy.deepcopy(window)
        second['opening_quota']['total_used'] += 1
        args[3].append(second)
    elif change == 'counter_reset': args[2]['total_used'] = 0
    else: del window['opening_quota']['total_used']
    with pytest.raises(ValueError):
        project(*args)


@pytest.mark.parametrize('amount', [True, float('nan'), float('inf'), -1, '0.0000001', 'not-money'])
def test_budget_values_cannot_loosen_on_invalid_amounts(amount):
    with pytest.raises(ValueError):
        usd_units(amount)


def test_no_windows_is_the_original_conservative_cumulative_rule():
    args = list(inputs())
    args[3] = []
    result = project(*args)
    assert result['model_debit_units'] == args[2]['total_used'] - args[1]['total_used']
    assert result['excluded_foreign_window_units'] == 0
