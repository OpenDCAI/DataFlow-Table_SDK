"""Final BIRD reports require a completed sweep and preserve unscored witnesses."""

import copy
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / 'experiments'))
import archive_our_bird_repeat as archive


def sample():
    cohort = [str(i) for i in range(300)]
    rows = {}
    for task in cohort[:-1]:
        rows[task] = {'task_id': task, 'arm': 'current', 'attempt': 1,
                      'record': {'task_id': task, 'phase1_passed': task == '0',
                                 'phase2_passed': False, 'total_reward': .5 if task == '0' else 0,
                                 'elapsed_seconds': 10, 'error_class': None,
                                 'metadata': {'model': 'claude-sonnet-5', 'model_step_limit': 20,
                                              'actual_model_calls': 1}}}
    infra = {'299': {'task_id': '299', 'arm': 'current', 'attempt': 2,
                     'record': {'task_id': '299', 'error_class': 'infra_failure',
                                'error': 'PRIVATE_ERROR_PAYLOAD',
                                'metadata': {'model': 'claude-sonnet-5'}}}}
    parent = {'state': 'controllers_closed', 'children': {'bird': {'exit_code': 0}}}
    bird = {'state': 'completed', 'arms': {'current': {'completed': 300, 'valid': 299,
            'infra': 1, 'p1': 1, 'p2': 0, 'reward': .5}}, 'workers': [{'pid': None}]}
    return cohort, rows, infra, 'claude-sonnet-5', parent, bird


def test_final_fixed_denominator_and_explicit_unscored_without_payloads():
    result = archive.summarize(*sample())
    assert result['status'] == 'closed_with_disclosed_unscored_tasks'
    assert result['fixed_denominator_p1_rate'] == 1 / 300
    assert result['fixed_denominator_avg_reward'] == .5 / 300
    assert result['valid_prefix_p1_rate'] == 1 / 299
    assert result['pending'] == 0 and result['unscored_count'] == 1
    assert result['unscored'][0]['task_id'] == '299'
    assert result['valid_only_p90_latency_seconds'] == 10
    assert 'PRIVATE_ERROR_PAYLOAD' not in str(result)


def test_partial_pass_before_infra_is_reconciled_but_not_counted_as_valid():
    args = list(sample())
    args[2]['299']['record'].update(phase1_passed=True, total_reward=.7)
    args[5]['arms']['current'].update(p1=2, reward=1.2)
    result = archive.summarize(*args)
    assert result['p1'] == 1 and result['reward_sum'] == .5
    assert result['excluded_infra_partial_scores'] == {'p1': 1, 'p2': 0, 'reward': .7}


def test_all_valid_round_has_no_unscored_or_pending_tasks():
    args = list(sample())
    last = copy.deepcopy(args[1]['298'])
    last['task_id'] = last['record']['task_id'] = '299'
    args[1]['299'] = last
    args[2].clear()
    args[5]['arms']['current'].update(valid=300, infra=0)
    result = archive.summarize(*args)
    assert result['status'] == 'closed_all_tasks_valid'
    assert result['valid_outcomes'] == 300 and result['unscored_count'] == 0
    assert result['pending'] == 0 and result['unscored'] == []


@pytest.mark.parametrize('kind', ['partial', 'stopped', 'live_slot', 'failed_controller',
                                  'missing_witness', 'wrong_witness_model', 'valid_mismatch',
                                  'pass_mismatch', 'reward_mismatch'])
def test_fail_closed_on_unfinished_or_inconsistent_evidence(kind):
    args = list(copy.deepcopy(sample()))
    if kind == 'partial':
        args[5]['arms']['current']['completed'] = 299
    elif kind == 'stopped':
        args[5]['state'] = 'stopped'
    elif kind == 'live_slot':
        args[5]['workers'][0]['pid'] = 42
    elif kind == 'failed_controller':
        args[4]['children']['bird']['exit_code'] = 1
    elif kind == 'missing_witness':
        args[2].clear()
    elif kind == 'wrong_witness_model':
        args[2]['299']['record']['metadata']['model'] = 'gpt-5.6-terra'
    elif kind == 'valid_mismatch':
        args[5]['arms']['current'].update(valid=298, infra=2)
    elif kind == 'pass_mismatch':
        args[5]['arms']['current']['p1'] = 2
    else:
        args[5]['arms']['current']['reward'] = 1
    with pytest.raises(ValueError):
        archive.summarize(*args)


def test_closed_ledger_retains_unknown_failed_usage_without_calling_it_free():
    accounting = {'starts': 2, 'receipts': 2, 'duplicates': [], 'malformed': [],
                  'unmatched_start_ids': [], 'unmatched_receipt_ids': [], 'unknown_usage': 1}
    archive.require_closed_accounting(accounting)
    assert accounting['unknown_usage'] == 1


@pytest.mark.parametrize('field,value', [('duplicates', ['x']), ('malformed', ['x']),
    ('unmatched_start_ids', ['x']), ('unmatched_receipt_ids', ['x']), ('receipts', 1)])
def test_final_ledger_must_pair_every_attempt(field, value):
    accounting = {'starts': 2, 'receipts': 2, 'duplicates': [], 'malformed': [],
                  'unmatched_start_ids': [], 'unmatched_receipt_ids': []}
    accounting[field] = value
    with pytest.raises(ValueError, match='accounting'):
        archive.require_closed_accounting(accounting)


def test_final_publication_rejects_actual_live_owner_before_reading_results(tmp_path, monkeypatch):
    monkeypatch.setattr(archive.formal, 'read', lambda path: {})
    monkeypatch.setattr(archive.live_check, 'owner_live', lambda root: True)
    with pytest.raises(ValueError, match='processes must exit'):
        archive.archive(tmp_path, tmp_path / 'result.json')


def test_recycled_pid_does_not_replace_the_terminal_sweep_gate(tmp_path, monkeypatch):
    monkeypatch.setattr(archive.formal, 'read', lambda path: {})
    monkeypatch.setattr(archive.live_check, 'owner_live', lambda root: False)
    monkeypatch.setattr(archive.rollover, 'readiness', lambda *args: 'not_ready')
    with pytest.raises(ValueError, match='Partial, stopped or failed'):
        archive.archive(tmp_path, tmp_path / 'result.json')
