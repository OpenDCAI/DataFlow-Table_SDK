import pytest

import prepare_worklist_validation as prep
from summarize_public_contract_pair import summarize


def fixture(tmp_path):
    prep.write(tmp_path / 'paid_authorization.json', {
        'task_id': 'synthea001', 'approval_question_id': 'new-small-diagnostic-permission'})
    receipts = [{'arm': arm, 'unfinished_attempt_ids': [], 'unknown_usage': 0, 'http_errors': 0,
                 'step_limit_exceeded': False, 'duplicate_or_cross_arm_ids': False,
                 'unmatched_terminal_ids': []} for arm in ('off', 'on')]
    prep.write(tmp_path / 'terminal_accounting_audit.json', {'arms': receipts,
        'requests_started': 4, 'requests_completed': 4, 'supervisor_unchanged': True})
    prep.write(tmp_path / 'paid_execution/report.json', {'state': 'completed',
        'jobs': [{'arm': arm, 'state': 'completed'} for arm in ('off', 'on')],
        'observed_account_delta_usd': 0.1})
    for arm in ('off', 'on'):
        prep.write(tmp_path / 'trials' / arm / 'summary.json', {
            'task_id': 'synthea001',
            'record': {'elapsed_seconds': 10, 'metadata': {}}, 'request_budget': {'limit': 20, 'used': 2},
            'score': {'submitted': 1, 'correct': int(arm == 'on'), 'rows': []}, 'usage': {}, 'module_calls': 1})
    return receipts


def test_valid_pair_keeps_diagnostic_separate_from_cohort(tmp_path):
    fixture(tmp_path)
    report = summarize(tmp_path)
    assert report['comparison']['off_correct'] == 0 and report['comparison']['on_correct'] == 1
    assert not report['whole_cohort_accuracy_updated'] and not report['historical_answers_merged']
    assert report['new_model_calls_for_summarization'] == 0
    assert report['task_id'] == 'synthea001'
    assert report['approval_question_id'] == 'new-small-diagnostic-permission'


def test_unknown_usage_never_becomes_a_valid_quality_comparison(tmp_path):
    receipts = fixture(tmp_path)
    receipts[1]['unknown_usage'] = 1
    prep.write(tmp_path / 'terminal_accounting_audit.json', {'arms': receipts,
        'requests_started': 4, 'requests_completed': 4, 'supervisor_unchanged': True})
    report = summarize(tmp_path)
    assert not report['rows'][1]['valid_outcome'] and report['comparison'] is None
    assert report['incomplete_usage_attempts'] == 1


def test_live_supervisor_cannot_be_summarized_as_closed(tmp_path):
    fixture(tmp_path)
    prep.write(tmp_path / 'paid_execution/report.json', {'state': 'running'})
    with pytest.raises(ValueError, match='closure'):
        summarize(tmp_path)


def test_wrong_task_is_not_silently_reported_under_the_new_experiment(tmp_path):
    fixture(tmp_path)
    path = tmp_path / 'trials/on/summary.json'
    row = prep.read(path)
    row['task_id'] = 'pendo001'
    prep.write(path, row)
    with pytest.raises(ValueError, match='task identity'):
        summarize(tmp_path)


def test_missing_terminal_usage_is_not_hidden_by_zero_terminal_errors(tmp_path):
    receipts = fixture(tmp_path)
    receipts[1]['unfinished_attempt_ids'] = ['interrupted-inflight']
    prep.write(tmp_path / 'terminal_accounting_audit.json', {'arms': receipts,
        'requests_started': 5, 'requests_completed': 4, 'supervisor_unchanged': True})
    report = summarize(tmp_path)
    assert report['missing_terminal_receipts'] == report['incomplete_usage_attempts'] == 1
    assert report['comparison'] is None and not report['rows'][1]['valid_outcome']
