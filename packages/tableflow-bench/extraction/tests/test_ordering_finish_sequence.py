from pathlib import Path

import pytest


@pytest.fixture
def sequencer(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[4] / 'experiments/spider33'))
    import finish_ordering_then_probe
    return finish_ordering_then_probe


def test_live_main_always_waits_even_when_stale_progress_looks_done(sequencer):
    assert sequencer.readiness(live=True, exit_receipt={'returncode': 0},
        progress={'state': 'completed', 'jobs': []}, account_closed=True) == 'wait_for_confirmed_live_main'


@pytest.mark.parametrize('receipt', [None, {'returncode': 1}])
def test_disappeared_or_failed_main_cannot_start_paid_work(sequencer, receipt):
    assert sequencer.readiness(live=False, exit_receipt=receipt,
        progress={'state': 'completed', 'jobs': []}, account_closed=True).startswith('stop_main_failed')


def test_no_paid_followup_until_full_scan_and_account_closure(sequencer):
    base = {'live': False, 'exit_receipt': {'returncode': 0}, 'account_closed': True}
    assert sequencer.readiness(**base, progress={'state': 'completed', 'jobs': [{'state': 'queued'}]}) == 'stop_main_not_fully_scanned'
    assert sequencer.readiness(**base, progress={'state': 'circuit_stopped', 'jobs': []}) == 'stop_main_not_completed'
    assert sequencer.readiness(live=False, exit_receipt={'returncode': 0},
        account_closed=False, progress={'state': 'completed', 'jobs': []}) == 'stop_missing_account_closure'
    assert sequencer.readiness(**base, progress={'state': 'completed', 'jobs': [{'state': 'completed'}]}) == 'ready_for_prepared_diagnostic'


def test_account_file_without_verified_closing_quota_is_not_closure(sequencer):
    assert not sequencer.account_verified({'final_snapshot_error': 'HTTPError'})
    account = {'initial': {'total_granted': 100}, 'final': {'total_granted': 100, 'total_available': 50},
               'observed_account_delta_usd': .1}
    assert sequencer.account_verified(account)
    account['final']['total_granted'] = 200
    assert not sequencer.account_verified(account)
