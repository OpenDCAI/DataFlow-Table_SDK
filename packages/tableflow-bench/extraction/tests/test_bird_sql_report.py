import importlib.util
import json
from pathlib import Path


_ROOT = Path(__file__).resolve().parents[4]
_SPEC = importlib.util.spec_from_file_location('bird_sql_report', _ROOT / 'experiments/bird_sql/report_pair.py')
report = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(report)


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding='utf-8')


def journal(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')


def plan(root):
    save(root / 'plan.json', {'benchmark': 'BIRD-SQL', 'tasks_per_arm': 2,
         'jobs': [['control52', 0], ['current', 0], ['control52', 1], ['current', 1]], 'question_ids': [0, 1]})


def record(identity, ex):
    return {'question_id': identity, 'entry_success': True, 'returned_table_match': ex,
            'score': {'ex': ex, 'gold_status': 'executed', 'pred_status': 'executed'}, 'seconds': 3.0}


def test_accounts_for_attempts_without_final_record(tmp_path):
    plan(tmp_path)
    journal(tmp_path / 'trials/current/1/attempt-starts/x.jsonl', [{'attempt_id': 'a'}, {'attempt_id': 'b'}])
    journal(tmp_path / 'trials/current/1/usage-ledger/x.jsonl', [{
        'attempt_id': 'a', 'http_status': 200, 'usage_known': True,
        'usage': {'prompt_tokens': 12, 'completion_tokens': 3}}])
    result = report.summarize(tmp_path)
    current = result['arms']['current']
    assert current['finished'] == 0
    assert current['starts'] == 2 and current['terminals'] == 1
    assert current['input_tokens'] == 12
    assert result['request_audit'][0]['unmatched_start_ids'] == ['b']
    assert not result['request_audit'][0]['record_present']


def test_pairs_are_not_best_of_and_continuation_takes_precedence(tmp_path):
    plan(tmp_path)
    save(tmp_path / 'closed.json', {'state': 'completed', 'observed_account_movement_usd': 0.1})
    save(tmp_path / 'continuation_progress.json', {'state': 'running', 'observed_account_movement_usd': 0.4})
    save(tmp_path / 'trials/control52/0/record.json', record(0, 1))
    save(tmp_path / 'trials/current/0/record.json', record(0, 0))
    save(tmp_path / 'trials/current/1/record.json', record(1, 1))
    result = report.summarize(tmp_path)
    assert result['paired_outcomes'] == {'control_only': 1}
    assert result['arms']['current']['sqlite_correct'] == 1
    assert result['state'] == 'running'
    assert result['observed_account_movement_usd'] == 0.4
    assert '| current | 2/2 | 1/2 (50.0%)' in report.markdown(result)


def test_bad_reference_is_not_counted_as_model_error(tmp_path):
    plan(tmp_path)
    row = record(0, None)
    row['score']['gold_status'] = 'timeout'
    save(tmp_path / 'trials/current/0/record.json', row)
    result = report.summarize(tmp_path)
    assert result['arms']['current']['sqlite_scored'] == 0
    assert result['failures'][0]['kind'] == 'reference_unscored'


def test_malformed_duplicate_and_unknown_usage_are_visible(tmp_path):
    path = tmp_path / 'task'
    journal(path / 'attempt-starts/x.jsonl', [{'attempt_id': 'a'}, {'attempt_id': 'a'}])
    journal(path / 'usage-ledger/x.jsonl', [{'attempt_id': 'b', 'http_status': 504}])
    with (path / 'usage-ledger/x.jsonl').open('a', encoding='utf-8') as stream:
        stream.write('{broken\n')
    result = report.audit_task(path)
    assert result['duplicate_ids'] == ['a']
    assert result['unmatched_terminal_ids'] == ['b']
    assert result['unknown_usage'] == 1 and result['http_errors'] == 1
    assert len(result['malformed']) == 1


def test_new_recovery_state_supersedes_old_closed_state(tmp_path):
    plan(tmp_path)
    save(tmp_path / 'recovery01_closed.json', {'state': 'stopped'})
    save(tmp_path / 'recovery02_progress.json', {'state': 'running', 'finished': [
        {'arm': 'current', 'question_id': 0, 'returncode': 1}]})
    result = report.summarize(tmp_path)
    assert result['state'] == 'running'
    assert result['finished_jobs'] == 1
    assert result['jobs_without_final_record'][0]['question_id'] == 0


def test_raw_passing_sql_from_transport_failure_is_not_quality_success(tmp_path):
    plan(tmp_path)
    for arm in ('current', 'control52'):
        save(tmp_path / f'trials/{arm}/0/record.json', record(0, 1))
    journal(tmp_path / 'trials/current/0/attempt-starts/x.jsonl', [{'attempt_id': 'a'}])
    journal(tmp_path / 'trials/current/0/usage-ledger/x.jsonl', [
        {'attempt_id': 'a', 'http_status': None, 'usage_known': False}])
    result = report.summarize(tmp_path)
    assert result['arms']['current']['sqlite_correct'] == 1
    assert result['arms']['current']['quality_sqlite_correct'] == 0
    assert result['arms']['current']['quality_exclusions'] == 1
    assert result['quality_paired_outcomes'] == {}
    assert result['quality_exclusions'][0]['raw_sql_ex_if_present'] == 1
