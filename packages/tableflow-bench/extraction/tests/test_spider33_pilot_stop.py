"""A spending stop with unstarted jobs must not look like a live measurement."""

import importlib.util
import json
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[4]


def load(relative):
    path = ROOT / relative
    spec = importlib.util.spec_from_file_location(path.stem + '_test', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize('state,active,expected', [
    ('circuit_stopped', 0, True), ('failed', 0, True), ('interrupted', 0, True),
    ('running', 1, False), ('running', 0, False), ('circuit_stopped', 1, False)])
def test_terminal_state_does_not_wait_for_never_dispatched_jobs(state, active, expected):
    report = load('experiments/spider33/pilot_report.py')
    progress = {'state': state, 'workers_active': active, 'jobs': [{'state': 'queued'}]}
    assert report.queue_is_terminal(progress) is expected


def test_stopped_partial_report_has_no_accuracy_or_live_wait_claim(tmp_path):
    report = load('experiments/spider33/pilot_report.py')
    (tmp_path / 'experiment_manifest.json').write_text(json.dumps({'pilot_tasks': ['one', 'two']}))
    (tmp_path / 'pilot').mkdir()
    (tmp_path / 'pilot/progress.json').write_text(json.dumps({'state': 'circuit_stopped',
        'workers_active': 0, 'jobs': [{'id': 'two__control', 'state': 'queued'}]}))
    result = report.build(tmp_path)
    assert result['queue_terminal'] and not result['complete']
    assert result['unstarted_jobs'] == ['two__control']
    assert result['next_action'] == 'inspect_terminal_failure_no_auto_retry'
    assert not result['target_33_percent_verified']


def test_spending_guard_is_not_reported_as_insufficient_account_balance():
    queue = load('packages/tableflow-bench/extraction/scripts/run_spider2_module_paired.py')
    assert queue.quota_guard_reason({'total_available': 900000}, {'total_available': 1000000},
                                   100000, 100000) == 'gateway_spend_limit'
    assert queue.quota_guard_reason({'total_available': 100000}, {'total_available': 1000000},
                                   100000, 100000) == 'gateway_quota_floor'
    assert queue.quota_guard_reason({'total_available': 999999}, {'total_available': 1000000},
                                   100000, 100000) is None
    assert queue.quota_guard_reason({'total_available': 900000}, None, None, None) is None
