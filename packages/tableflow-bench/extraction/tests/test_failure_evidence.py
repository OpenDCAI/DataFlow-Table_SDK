from copy import deepcopy

import pytest

from tableflow.extraction.core.failure_evidence import extraction_failure_evidence, phase_observation


def test_executed_empty_phase_is_distinct_from_missing_query_result():
    fast = {'success': True, 'last_sql': 'SELECT id FROM records WHERE false',
            'query_result_data': {'columns': ['id'], 'data': [], 'row_count': 0}}
    repair = {'success': False, 'last_sql': fast['last_sql'], 'query_result_data': None, 'error': ''}
    before = deepcopy(fast)
    packet = extraction_failure_evidence(repair, fast_result=fast, repair_result=repair)
    assert packet['phases']['fast']['execution_observation'] == 'executed_empty'
    assert packet['phases']['repair']['execution_observation'] == 'unverified'
    assert packet['selected_sql'] == fast['last_sql'] and fast == before
    assert packet['model_calls'] == 0 and not packet['accepted_for_delivery']
    assert 'syntax error' in packet['instruction']


def test_successful_trace_can_explain_failure_without_a_retained_dataframe():
    observed = phase_observation({'success': False, 'last_sql': 'SELECT id FROM records',
        'sql_history': [{'sql': 'SELECT id FROM records', 'success': True, 'row_count': 0}]})
    assert observed['execution_observation'] == 'executed_empty'
    assert observed['observed_result']['source'] == 'successful_sql_history'
    different = phase_observation({'success': False, 'last_sql': 'SELECT other FROM records',
        'sql_history': [{'sql': 'SELECT id FROM records', 'success': True, 'row_count': 0}]})
    assert different['execution_observation'] == 'unverified'


def test_partial_rows_and_missing_results_are_not_certified_as_empty():
    for data in (None, {}, {'data': [], 'columns': ['id'], 'row_count': 100},
                 {'data': [], 'columns': ['id'], 'row_count': None},
                 {'data': [], 'columns': ['id'], 'row_count': 0}):
        assert phase_observation({'success': False, 'query_result_data': data})['execution_observation'] == 'unverified'


def test_no_source_rows_or_unbounded_sql_are_forwarded():
    result = {'success': False, 'last_sql': 'SELECT id FROM records',
              'query_result_data': {'columns': ['id'], 'data': [{'id': 'PRIVATE_ROW'}], 'row_count': 1}}
    report = extraction_failure_evidence(result, fast_result={**result, 'success': True}, maximum_sql_characters=5)
    assert not report['selected_sql_included'] and 'selected_sql' not in report
    assert 'PRIVATE_ROW' not in str(report)
    assert report['phases']['fast']['execution_observation'] == 'executed_nonempty'
    assert extraction_failure_evidence({**result, 'success': True}) is None
    with pytest.raises(ValueError):
        extraction_failure_evidence(result, maximum_sql_characters=0)
