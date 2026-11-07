"""Money reconciliation never substitutes task quality, unknown usage or duplicates."""

import importlib.util
import json
from pathlib import Path
import sys

import pytest


ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / 'experiments'))
spec = importlib.util.spec_from_file_location('evaluation_spend_audit', ROOT / 'experiments/audit_evaluation_spend.py')
audit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(audit)


def write_events(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')


def test_copied_events_are_not_double_counted_but_conflicts_are_reported(tmp_path):
    original = tmp_path / 'a/receipts.jsonl'
    copied = tmp_path / 'b/receipts.jsonl'
    row = {'attempt_id': 'same', 'usage_known': False}
    write_events(original, [row])
    write_events(copied, [row])
    _, receipts, problems = audit.load_events([original, copied])
    assert len(receipts) == 1 and not problems and len(receipts['same']['paths']) == 2
    write_events(copied, [{**row, 'http_status': 200}])
    _, receipts, problems = audit.load_events([original, copied])
    assert receipts['same']['conflict'] and problems[0]['kind'] == 'conflicting_identity'


def test_unknown_usage_is_not_a_known_free_reply_and_cache_is_a_subset():
    assert audit.usage({})['usage_known'] is False
    result = audit.usage({'usage_known': True, 'usage': {'input_tokens': 100,
        'output_tokens': 5, 'input_tokens_details': {'cached_tokens': 70}}})
    assert result['usage_known'] and result['input_tokens'] == 100 and result['cached_input_subset'] == 70
    assert audit.usage({'usage_known': True, 'usage': {'prompt_tokens': 0, 'completion_tokens': 0}})['usage_known']


def test_bird_and_spider_calls_map_to_actual_trial_not_to_benchmark_total(tmp_path, monkeypatch):
    monkeypatch.setattr(audit, 'ROOT', tmp_path)
    base = tmp_path / 'runs/latest_our_gpt_repeats_20261106/replicate-01'
    result = audit.project_location(base / 'bird/trials/current/task/attempt-02/agent/receipts.jsonl')
    assert result[0].as_posix().endswith('bird/trials/current/task/attempt-02')
    assert result[1:3] == ('bird-interact', 'task')
    result = audit.project_location(base / 'spider/task__enhanced/trial/usage-ledger/worker.jsonl')
    assert result[0].as_posix().endswith('spider/task__enhanced') and result[2] == 'task'


def call(identity='one', **extra):
    return {'attempt_id': identity, 'project_id': 'task', 'model': 'model',
        'input_tokens': 100, 'output_tokens': 5, 'usage_known': True, 'conflicting_event': False,
        'estimated_finished_utc': '2026-11-07T00:00:00+00:00', 'backend_billed_usd': None, **extra}


def test_backend_signature_match_is_explicitly_unique_and_not_a_full_invoice():
    calls = [call()]
    bill = {'audit_row': 1, 'type': 2, 'model_name': 'group/model', 'prompt_tokens': 100,
            'completion_tokens': 5, 'created_at': 1794009600, 'quota': 1000}
    matched = audit.match_billing(calls, [bill])
    assert matched[0]['status'] == 'matched'
    assert calls[0]['backend_billed_usd'] == .002
    calls = [call('one'), call('two')]
    assert audit.match_billing(calls, [bill])[0]['status'] == 'unmatched_or_ambiguous'
    assert all(row['backend_billed_usd'] is None for row in calls)


def test_http_200_does_not_turn_a_failed_project_into_a_correct_one(tmp_path, monkeypatch):
    monkeypatch.setattr(audit, 'ROOT', tmp_path)
    relative = Path('latest_our_gpt_repeats_20261106/replicate-01/bird/trials/current/task/attempt-01')
    directory = tmp_path / 'runs' / relative
    directory.mkdir(parents=True)
    (directory / 'record.json').write_text(json.dumps({'phase1_passed': False, 'phase2_passed': False,
        'actions': [{'action': 'submit_sql'}], 'error_class': 'agent_failure',
        'error': 'Model did not return a valid JSON action object.'}))
    outcome = audit.describe_project(relative)
    assert outcome['scope'] == 'formal' and outcome['outcome'] == 'agent_failure'
    assert outcome['submitted'] == 1 and outcome['failure_category'] == 'json_protocol'


def test_134_style_preflight_errors_can_be_inventoried_without_fake_api_attempts(tmp_path, monkeypatch):
    monkeypatch.setattr(audit, 'ROOT', tmp_path)
    path = tmp_path / 'runs/latest_our_gpt_repeats_20261106/replicate-02/spider/task__enhanced/preflight.stdout.log'
    path.parent.mkdir(parents=True)
    path.write_text('ValueError: Owned trial directory required.')
    calls, projects, _ = audit.local_inventory([path], audit.stamp('2000-01-01T00:00:00Z'),
                                               audit.stamp('2099-01-01T00:00:00Z'))
    assert calls == [] and len(projects) == 1
    assert next(iter(projects.values()))['outcome'] == 'local_preflight_path_error'


def test_naive_financial_timestamp_is_rejected():
    with pytest.raises(ValueError, match='timezone'):
        audit.stamp('2026-11-07T08:00:00')


def test_paid_but_missing_trial_summary_is_not_labeled_an_offline_success(tmp_path, monkeypatch):
    monkeypatch.setattr(audit, 'ROOT', tmp_path)
    project = tmp_path / 'runs/latest_our_gpt_repeats_20261106/replicate-01/spider/task__enhanced'
    project.mkdir(parents=True)
    (project / 'preflight.stdout.log').write_text('ready')
    (project / 'preflight').mkdir()
    (project / 'preflight/preflight.json').write_text('{"ready_for_model":true}')
    base = {'attempt_id': 'call', 'time_utc': '2026-11-06T12:00:00Z', 'requested_model': 'model'}
    start, receipt = project / 'trial/attempt-starts/w.jsonl', project / 'trial/usage-ledger/w.jsonl'
    write_events(start, [base])
    write_events(receipt, [{**base, 'elapsed_seconds': 1, 'http_status': 200, 'usage_known': True,
                          'usage': {'prompt_tokens': 10, 'completion_tokens': 5}}])
    calls, projects, _ = audit.local_inventory([start, receipt], audit.stamp('2026-11-06T00:00:00Z'),
                                               audit.stamp('2026-11-07T00:00:00Z'))
    assert calls[0]['project_outcome'] == 'interrupted_after_preflight_without_trial_summary'
    assert next(iter(projects.values()))['quality_valid'] is False


def test_quota_windows_reconcile_credits_without_mislabeling_them_as_spending():
    anchors = [
        {'time_utc': '2026-11-06T00:00:00Z', 'following_window': 'one',
         'quota': {'total_used': 20, 'total_granted': 100, 'total_available': 80}},
        {'time_utc': '2026-11-07T00:00:00Z', 'following_window': None,
         'quota': {'total_used': 35, 'total_granted': 110, 'total_available': 75}}]
    row = audit.reconcile_windows(anchors)[0]
    assert row['observed_account_debit_usd'] == 15 / 500000
    assert row['additional_granted_usd'] == 10 / 500000
    with pytest.raises(ValueError, match='chronologically'):
        audit.reconcile_windows(list(reversed(anchors)))


def test_csv_does_not_activate_formulas_from_untrusted_identifiers(tmp_path):
    path = tmp_path / 'out.csv'
    audit.write_csv(path, [{'model': '=UNTRUSTED()', 'tokens': 10}])
    assert "'=UNTRUSTED()" in path.read_text(encoding='utf-8-sig')
