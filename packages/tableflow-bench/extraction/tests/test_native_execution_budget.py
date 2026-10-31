"""Native materialization never presents a budget-truncated table as success."""

import duckdb
import pandas as pd
import pytest

from tableflow.extraction.core.execution_budget import (
    NativeExecutionBudgetExceeded, execute_dataframe, native_execution_budget,
)
from tableflow.extraction.core.native_engine import _execute_duckdb_query


def test_default_remains_unrestricted_and_matches_dataframe_types():
    frames = {'t': pd.DataFrame({'id': [1, 2], 'name': ['a', None]})}
    expected = _execute_duckdb_query(frames, 'SELECT * FROM t')
    with native_execution_budget(maximum_rows=2):
        actual = _execute_duckdb_query(frames, 'SELECT * FROM t')
    pd.testing.assert_frame_equal(actual, expected)
    expected_empty = _execute_duckdb_query(frames, 'SELECT * FROM t WHERE false')
    with native_execution_budget(maximum_rows=0):
        empty = _execute_duckdb_query(frames, 'SELECT * FROM t WHERE false')
    pd.testing.assert_frame_equal(empty, expected_empty)


def test_cartesian_product_fails_without_fetching_the_entire_result():
    frames = {'t': pd.DataFrame({'id': range(1000)})}
    with native_execution_budget(maximum_rows=100):
        with pytest.raises(NativeExecutionBudgetExceeded, match='No partial result was delivered'):
            _execute_duckdb_query(frames, 'SELECT a.id,b.id FROM t a CROSS JOIN t b')
    # A materialization failure does not leak its scoped budget to later calls.
    assert len(_execute_duckdb_query(frames, 'SELECT * FROM t')) == 1000


def test_chunked_results_preserve_order_and_complete_boundary():
    with duckdb.connect() as connection:
        sql = 'SELECT i, i::DECIMAL(12,2) AS amount FROM range(5000) t(i) ORDER BY i DESC'
        expected = execute_dataframe(connection, sql)
        with native_execution_budget(maximum_rows=5000):
            actual = execute_dataframe(connection, sql)
        pd.testing.assert_frame_equal(actual, expected)
        with native_execution_budget(maximum_rows=4999):
            with pytest.raises(NativeExecutionBudgetExceeded, match='4999 result rows'):
                execute_dataframe(connection, sql)


def test_string_memory_budget_is_separate_from_row_budget():
    with duckdb.connect() as connection, native_execution_budget(maximum_rows=10, maximum_bytes=10):
        with pytest.raises(NativeExecutionBudgetExceeded, match='DataFrame exceeds'):
            execute_dataframe(connection, "SELECT repeat('x',1000) AS message")


def test_nested_budgets_restore_the_outer_scope():
    with duckdb.connect() as connection, native_execution_budget(maximum_rows=1):
        with native_execution_budget(maximum_rows=2):
            assert len(execute_dataframe(connection, 'SELECT * FROM range(2)')) == 2
        with pytest.raises(NativeExecutionBudgetExceeded):
            execute_dataframe(connection, 'SELECT * FROM range(2)')


def test_timeout_interrupts_sql_and_does_not_poison_the_next_execution():
    import time
    with duckdb.connect(config={'threads': 1}) as connection:
        connection.create_function('slow', lambda value: (time.sleep(0.1), value)[1], [int], int)
        with native_execution_budget(maximum_rows=10, timeout_seconds=0.02):
            with pytest.raises(NativeExecutionBudgetExceeded, match='timeout'):
                execute_dataframe(connection, 'SELECT slow(i) FROM range(4) t(i)')
        assert execute_dataframe(connection, 'SELECT 1').iloc[0, 0] == 1


@pytest.mark.parametrize('bounds', [dict(maximum_rows=-1), dict(maximum_rows=True),
    dict(maximum_rows=1, maximum_bytes=-1), dict(maximum_rows=1, timeout_seconds=0),
    dict(maximum_rows=1, timeout_seconds=float('nan')), dict(maximum_rows=1, timeout_seconds=float('inf'))])
def test_bad_budgets_fail_before_query_dispatch(bounds):
    with pytest.raises(ValueError):
        with native_execution_budget(**bounds):
            raise AssertionError('Invalid budget must not become active')


def test_actual_entry_can_repair_a_budget_failure_without_a_partial_delivery(tmp_path, monkeypatch):
    from tableflow.extraction import ExtractionEntry
    from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent
    from tableflow.extraction.agents.repair_agent import ClaudeRepairAgent
    import requests
    import httpx
    import json
    source = tmp_path / 'invoices.csv'
    pd.DataFrame({'id': range(100), 'amount': range(100)}).to_csv(source, index=False)
    calls = []

    def chat(self, messages, **kwargs):
        calls.append(messages)
        sql = ('SELECT a.id,a.amount FROM invoices a CROSS JOIN invoices b WHERE a.amount>95'
               if len(calls) == 1 else 'SELECT id,amount FROM invoices WHERE amount>95')
        return {'content': json.dumps({'sql': sql}), 'usage': {}}

    monkeypatch.setattr(OpenAISQLAgent, '_chat', chat)
    monkeypatch.setattr(requests.sessions.Session, 'request', lambda *args, **kwargs: pytest.fail('No provider call'))
    monkeypatch.setattr(httpx.Client, 'send', lambda *args, **kwargs: pytest.fail('No HTTPX call'))
    monkeypatch.setattr(httpx.AsyncClient, 'send', lambda *args, **kwargs: pytest.fail('No async HTTPX call'))
    monkeypatch.setattr(ClaudeRepairAgent, 'run', lambda *args, **kwargs: pytest.fail('Unexpected SDK repair'))
    with native_execution_budget(maximum_rows=10):
        result = ExtractionEntry(model_name='offline', fast_model_name='offline', pipeline_mode='hybrid',
            fast_api_base='http://offline.invalid/v1', fast_api_key='offline', settings_path=None,
            fast_candidate_mode='adaptive', repair_mode='evidence_v2',
            base_savedir=str(tmp_path / 'artifacts')).extract(
                question='Return invoice ids and amounts above 95.', datasource_specs=[{
                    'id': 1, 'name': 'invoices', 'type': 'csv', 'connection_config': {'file_path': str(source)}}])
    assert result['success'], result.get('error')
    assert result['query_result_data']['row_count'] == 4
    assert len(calls) == 2
    assert 'Native SQL execution budget exceeded' in json.dumps(calls[1])
