from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / 'experiments/spider33'))
from wait_for_contract_fragments_probe import ready


def receipts():
    return {'returncode': 0}, {'state': 'completed', 'jobs': [{'state': 'completed'}]}, {
        'initial': {'total_granted': 100}, 'final': {'total_granted': 100, 'total_available': 70},
        'observed_account_delta_usd': 0.1}


def test_confirmed_live_process_always_waits_even_if_stale_completion_files_exist():
    exit_receipt, progress, account = receipts()
    assert ready(live=True, exit_receipt=exit_receipt, progress=progress, account=account) == 'wait_for_live_recovery'


def test_missing_process_is_not_itself_permission_to_start_paid_diagnostic():
    assert ready(live=False, exit_receipt=None, progress=None, account=None) == 'stop_recovery_failed_or_disappeared'


@pytest.mark.parametrize('change', ['running_job', 'missing_account', 'unknown_balance', 'grant_changed'])
def test_incomplete_or_unverified_closure_stops(change):
    exit_receipt, progress, account = receipts()
    if change == 'running_job':
        progress['jobs'][0]['state'] = 'running'
    elif change == 'missing_account':
        account = None
    elif change == 'unknown_balance':
        account['final'].pop('total_available')
    else:
        account['final']['total_granted'] = 101
    assert ready(live=False, exit_receipt=exit_receipt, progress=progress, account=account).startswith('stop_')


def test_verified_terminal_receipts_allow_prepared_diagnostic():
    exit_receipt, progress, account = receipts()
    assert ready(live=False, exit_receipt=exit_receipt, progress=progress, account=account) == 'ready'
