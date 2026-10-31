import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / 'experiments/bird_interact'))
from trace_oracle_mismatches import explain, install_trace, result_shape, selected_tasks


def test_selects_only_unresolved_cases_from_completed_check():
    report = {'complete': True, 'completed_cases': 300, 'failures': [
        {'task_id': 'a', 'phases': [{'kind': 'official_comparator_rejected_reference_cause_unresolved'}]},
        {'task_id': 'b', 'phases': [{'kind': 'reference_sql_syntax_error'}]}]}
    assert selected_tasks(report) == ['a']
    with pytest.raises(ValueError):
        selected_tasks({**report, 'complete': False})


def test_empty_and_unordered_shapes_are_not_confused_with_matching_order():
    assert result_shape([], lambda rows: rows)['row_count'] == 0
    left = result_shape([(1,), (2,)], lambda rows: rows)
    right = result_shape([(2,), (1,)], lambda rows: rows)
    assert left['ordered_sha256'] != right['ordered_sha256']
    assert left['set_sha256'] == right['set_sha256']
    events = [{'phase': 2, 'event': 'compare', 'verdict': 0, 'executions': [
        {'result': result_shape([], lambda rows: rows)}, {'result': result_shape([], lambda rows: rows)}]}]
    assert explain(events, 2)['observed_reasons'] == ['official_comparator_rejects_two_empty_results']
    assert not explain(events, 1)['observed_reasons']


def test_trace_returns_exact_original_values_and_restores_thread_trace(tmp_path):
    import sys

    result = ([(1,)], None, False, [('id',)])
    execution_count = []

    def execute(*args, **kwargs):
        execution_count.append(1)
        return result

    utils = SimpleNamespace(execute_queries=execute, preprocess_results=lambda value: value)

    def compare(*args):
        utils.execute_queries('SELECT 1', 'isolated')
        utils.execute_queries('SELECT 1', 'isolated')
        return 1

    utils.ex_base = compare
    verdict = SimpleNamespace(model_dump=lambda: {'passed': True})
    db = SimpleNamespace(execute_queries=execute, ex_base=compare,
                         _submit_sql_sync=lambda *args: verdict)
    events = install_trace(db, utils, tmp_path)
    assert utils.execute_queries('SELECT 1', 'isolated') is result
    assert db.ex_base(None, None, None, None) == 1
    previous = sys.gettrace()
    assert db._submit_sql_sync('task', 'SELECT 1', {}, {}, {}) is verdict
    assert sys.gettrace() is previous
    assert len(execution_count) == 3
    assert any(row['event'] == 'compare' and row['verdict'] == 1 for row in events)
    assert len((tmp_path / 'trace.jsonl').read_text().splitlines()) == len(events)


def test_execution_errors_remain_distinct_from_empty_result_mismatch():
    events = [{'phase': 1, 'event': 'compare', 'verdict': 0, 'executions': [
        {'result': {'kind': 'none', 'row_count': 0}, 'error': 'SQL error'},
        {'result': {'kind': 'none', 'row_count': 0}, 'error': None}]}]
    assert explain(events, 1)['observed_reasons'] == ['execution_error_inside_comparator']


def test_non_row_return_is_not_reported_as_an_empty_query_rowset():
    events = [{'phase': 1, 'event': 'compare', 'verdict': 0, 'executions': [
        {'result': {'kind': 'none', 'row_count': 0}},
        {'result': {'kind': 'none', 'row_count': 0}}]}]
    assert explain(events, 1)['observed_reasons'] == ['official_comparator_rejects_no_row_result']
