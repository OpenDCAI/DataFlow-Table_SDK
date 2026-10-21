"""Accounting and population invariants for paired development comparisons."""

import importlib.util
import json
from pathlib import Path
import subprocess
import sys

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / 'scripts/compare_extraction_routes.py'
spec = importlib.util.spec_from_file_location('extraction_route_comparison', SCRIPT)
comparison = importlib.util.module_from_spec(spec)
spec.loader.exec_module(comparison)


def write_json(path, value, lines=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(('\n'.join(json.dumps(row) for row in value) if lines else json.dumps(value)), encoding='utf-8')


@pytest.fixture
def run(tmp_path):
    write_json(tmp_path / 'run_config.json', {'tasks': ['case/l0'], 'context_mode': 'routed'})
    write_json(tmp_path / 'records.jsonl', [{'task': 'case/l0', 'level': 'l0', 'correct': True,
        'execution_success': True, 'elapsed_seconds': 12,
        'hybrid_metrics': {'initial_context_route': 'lean', 'escalated': True, 'escalation_reasons': ['empty_result']}}], True)
    starts = [{'attempt_id': key, 'task': 'case/l0', 'time_utc': '2026-10-17T00:00:00+00:00'}
              for key in ('success', 'error', 'pending')]
    write_json(tmp_path / 'attempt-starts/worker.jsonl', starts, True)
    write_json(tmp_path / 'usage-ledger/worker.jsonl', [
        {**starts[0], 'http_status': 200, 'usage_known': True, 'message_chars': 100,
         'usage': {'prompt_tokens': 20, 'completion_tokens': 4, 'prompt_tokens_details': {'cached_tokens': 5}},
         'elapsed_seconds': 8, 'finish_reason': 'stop'},
        {**starts[1], 'http_status': 503, 'usage_known': False, 'usage': None,
         'message_chars': 100, 'elapsed_seconds': 2},
    ], True)
    return tmp_path


def test_all_attempts_are_counted_without_treating_unknown_cost_as_zero(run):
    summary, _ = comparison.describe(run)
    assert summary['requests'] == 2
    assert summary['request_errors'] == 1
    assert summary['requests_without_usage'] == 1
    assert summary['unfinished_attempts'] == 1
    assert summary['input_tokens'] == 20
    assert summary['cached_input_tokens'] == 5
    assert summary['estimated_cost_usd'] is None
    assert summary['routes'] == {'lean': 1}
    assert summary['mean_task_minus_http_seconds'] == 2


def test_duplicate_request_ids_are_not_silently_double_counted(run):
    path = run / 'usage-ledger/worker.jsonl'
    rows = comparison.read_lines(path)
    write_json(path, [*rows, rows[0]], True)
    with pytest.raises(ValueError, match='Duplicate'):
        comparison.describe(run)


def test_unjournaled_responses_are_rejected(run):
    path = run / 'attempt-starts/worker.jsonl'
    write_json(path, comparison.read_lines(path)[1:], True)
    with pytest.raises(ValueError, match='write-ahead'):
        comparison.describe(run)


def test_unexpected_tasks_in_usage_ledger_are_rejected(run):
    path = run / 'usage-ledger/worker.jsonl'
    rows = comparison.read_lines(path)
    rows[0]['task'] = 'other/l0'
    write_json(path, rows, True)
    with pytest.raises(ValueError, match='outside'):
        comparison.describe(run)


def test_percentiles_use_linear_interpolation():
    assert comparison.percentile([4, 1, 3, 2], .5) == 2.5
    assert comparison.percentile([], .9) is None


def test_incomplete_trial_does_not_report_full_cohort_accuracy(run):
    path = run / 'run_config.json'
    config = json.loads(path.read_text(encoding='utf-8'))
    config['tasks'].append('case/l1')
    write_json(path, config)
    summary, _ = comparison.describe(run)
    assert not summary['complete']
    assert summary['correct'] == 1 and summary['completed'] == 1 and summary['planned'] == 2
    assert summary['accuracy'] is None


def test_actual_data_evidence_route_takes_precedence_over_legacy_or_configured_route(run):
    path = run / 'records.jsonl'
    rows = comparison.read_lines(path)
    rows[0]['evidence_route'] = 'grounded'
    write_json(path, rows, True)
    summary, _ = comparison.describe(run)
    assert summary['routes'] == {'grounded': 1}


def test_failed_task_attempt_latency_is_not_discarded_when_replaced_by_recovery(run):
    path = run / 'records.jsonl'
    rows = comparison.read_lines(path)
    failure = {**rows[0], 'correct': False, 'execution_success': False, 'elapsed_seconds': 90}
    write_json(path, [failure, *rows], True)
    summary, _ = comparison.describe(run)
    assert summary['task_attempts'] == 2 and summary['completed'] == 1
    assert summary['mean_seconds'] == 12
    assert summary['mean_all_attempt_seconds'] == 102
    assert summary['mean_task_minus_http_seconds'] == 92


def test_goal_report_uses_requested_target_instead_of_the_previous_target(tmp_path):
    reference = tmp_path / 'reference'
    cohort = [f'case{i}/l0' for i in range(60)]
    write_json(reference / 'run_config.json', {'tasks': cohort})
    trial = tmp_path / 'trials/full'
    write_json(trial / 'run_config.json', {'tasks': cohort, 'workers': 2, 'sources': {}})
    write_json(trial / 'records.jsonl', [{'task': task, 'correct': i < 51,
        'execution_success': True, 'elapsed_seconds': 1} for i, task in enumerate(cohort)], True)
    output = tmp_path / 'report.json'
    subprocess.run([sys.executable, str(SCRIPT.with_name('report_extraction_goal.py')),
        '--run-root', str(tmp_path / 'trials'), '--reference-run', str(reference),
        '--target-correct', '52', '--output', str(output)], check=True, capture_output=True, text=True)
    report = json.loads(output.read_text(encoding='utf-8'))
    assert report['target_correct'] == 52
    assert not report['runs'][0]['target_met']
    assert report['runs'][0]['complete'] and report['runs'][0]['correct'] == 51


def test_saved_answer_review_counts_usage_but_cannot_become_a_full_task_score(tmp_path):
    cohort = ['case/l0', 'case/l1']
    reference = tmp_path / 'reference'
    write_json(reference / 'run_config.json', {'tasks': cohort})
    probe = tmp_path / 'trials/probe'
    write_json(probe / 'run_config.json', {'tasks': cohort,
        'entry_point': 'OpenAISQLAgent.finalize_semantic_guard', 'sources': {}})
    write_json(probe / 'records.jsonl', [{'task': task, 'correct': True,
        'execution_success': True, 'elapsed_seconds': 1} for task in cohort], True)
    event = {'task': cohort[0], 'attempt_id': 'probe-request', 'http_status': 200,
             'usage_known': True, 'usage': {'prompt_tokens': 11, 'completion_tokens': 3}}
    write_json(probe / 'attempt-starts/probe.jsonl', [event], True)
    write_json(probe / 'usage-ledger/probe.jsonl', [event], True)
    output = tmp_path / 'report.json'
    subprocess.run([sys.executable, str(SCRIPT.with_name('report_extraction_goal.py')),
        '--run-root', str(tmp_path / 'trials'), '--reference-run', str(reference),
        '--target-correct', '2', '--output', str(output)], check=True, capture_output=True, text=True)
    report = json.loads(output.read_text(encoding='utf-8'))
    saved = report['runs'][0]
    assert saved['evaluation_kind'] == 'saved_answer_review_only' and saved['workers'] is None
    assert saved['full_accuracy'] is None and not saved['target_met'] and not saved['target_cohort']
    assert report['all_trial_totals']['requests'] == 1
    assert report['all_trial_totals']['input_tokens'] == 11
