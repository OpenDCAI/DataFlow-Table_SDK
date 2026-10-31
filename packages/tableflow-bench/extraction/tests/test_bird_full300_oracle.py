import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / 'experiments/bird_interact'))
from check_full300_oracle import configure_official, database_names, load_tasks, sql_text, summary
from report_oracle_selfcheck import phase_failure_kind, summarize as summarize_report


def test_reference_sql_preserves_all_statements():
    assert sql_text('SELECT 1') == 'SELECT 1'
    assert sql_text(['CREATE VIEW x AS SELECT 1;', 'SELECT * FROM x;']) == 'CREATE VIEW x AS SELECT 1;;\nSELECT * FROM x;'
    for invalid in (None, [], '', [''], ['SELECT 1', 7]):
        with pytest.raises(ValueError):
            sql_text(invalid)


def test_oracle_names_are_short_distinct_and_not_source_names():
    row = {'selected_database': 'long_database_name'}
    task, database, snapshot = database_names(row, 'orabcdef1234', 299)
    assert database == row['selected_database'] + '__' + task
    assert snapshot == database + '__p1snap'
    assert len(snapshot.encode()) <= 63
    assert database_names(row, 'orabcdef1234', 298) != (task, database, snapshot)
    with pytest.raises(ValueError):
        database_names({'selected_database': 'x' * 55}, 'orabcdef1234', 299)
    with pytest.raises(ValueError):
        database_names({'selected_database': "unsafe';"}, 'orabcdef1234', 299)


def test_only_exact_manifest_is_accepted(tmp_path):
    ids = [f'task_{i}' for i in range(300)]
    path = tmp_path / 'data.jsonl'
    path.write_text('\n'.join(json.dumps({'instance_id': task}) for task in reversed(ids)), encoding='utf-8')
    config = {'task_ids': ids, 'scoring_data': str(path)}
    assert [r['instance_id'] for r in load_tasks(config)] == ids
    with pytest.raises(ValueError):
        load_tasks({**config, 'task_ids': ids[:-1] + [ids[0]]})
    path.write_text(path.read_text() + '\n' + json.dumps({'instance_id': ids[0]}), encoding='utf-8')
    with pytest.raises(ValueError):
        load_tasks(config)


def test_oracle_outcomes_are_explicitly_not_solver_scores():
    result = summary([{'p1_passed': True, 'p2_passed': False}, {'error': {'type': 'Timeout'}}], 300)
    assert result['real_model_calls'] == 0
    assert result['agent_evaluation'] is False
    assert result['attempts'] == 2 and result['p1_passed'] == 1 and result['both_passed'] == 0
    assert result['errors'] == 1


def test_model_entry_point_is_denied_without_reading_real_credentials(tmp_path, monkeypatch):
    import os

    monkeypatch.setattr(os, 'environ', dict(os.environ))
    monkeypatch.setattr(sys, 'path', list(sys.path))
    monkeypatch.setitem(sys.modules, 'shared.llm', None)
    monkeypatch.chdir(tmp_path)
    os.environ['EXAMPLE_API_KEY'] = 'fake-secret-for-test'
    configure_official(tmp_path, tmp_path)
    assert 'EXAMPLE_API_KEY' not in os.environ
    assert os.environ['BIRD_API_BASE'] == 'http://127.0.0.1:1'
    assert os.environ['BIRD_API_KEY'] == 'oracle-no-model'
    with pytest.raises(RuntimeError, match='forbidden'):
        sys.modules['shared.llm'].call_llm('must not send this')
    assert (tmp_path / 'model_call_denied.jsonl').is_file()


def test_reference_rejection_does_not_invent_a_failure_for_unreached_phase():
    report = summarize_report({'task_ids': ['a', 'b']}, [
        {'task_id': 'a', 'submissions': [{'passed': False, 'message': '[exec_err_flg] syntax error near FROM'}]},
        {'task_id': 'b', 'submissions': [{'passed': True}, {'passed': False, 'message': 'Your SQL is not correct.'}]},
    ])
    assert report['phase_counts']['p1']['attempted'] == 2
    assert report['phase_counts']['p2']['attempted'] == 1
    assert report['phase_counts']['p2']['not_attempted'] == 1
    assert report['reference_failure_cases'] == 2
    assert report['runtime_errors'] == report['cleanup_errors'] == 0
    assert report['failures'][0]['phases'][0]['kind'] == 'reference_sql_syntax_error'
    assert 'unresolved' in report['failures'][1]['phases'][0]['kind']


def test_reference_runtime_error_is_not_mislabeled_as_model_incorrectness():
    report = summarize_report({'task_ids': ['a', 'b']}, [{'task_id': 'a', 'error': {'type': 'Timeout'}}])
    assert report['runtime_errors'] == 1
    assert report['phase_counts']['p1']['attempted'] == 0
    assert report['not_yet_checked'] == ['b']
    assert phase_failure_kind('[exec_err_flg] SQL execution timed out') == 'reference_sql_execution_timeout'
    with pytest.raises(ValueError, match='Duplicate'):
        summarize_report({'task_ids': ['a', 'b']}, [{'task_id': 'a'}, {'task_id': 'a'}])
