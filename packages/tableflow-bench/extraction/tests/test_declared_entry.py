from unittest.mock import patch

import pandas as pd
import pytest

from tableflow.extraction import ExtractionEntry


@pytest.fixture
def specs(tmp_path):
    path = tmp_path / 'items.csv'
    pd.DataFrame({'id': [1, 2], 'amount': [5, 7]}).to_csv(path, index=False)
    return [{'name': 'items', 'type': 'csv', 'connection_config': {'file_path': str(path), 'table_name': 'items'}}]


def fallback(entry):
    calls = []
    class Agent:
        async def run(self, **kwargs):
            calls.append(kwargs)
            return {'success': True, 'last_sql': 'SELECT id FROM items',
                    'query_result_data': {'columns': ['id'], 'row_count': 2, 'data': [{'id': 1}, {'id': 2}]}}
    entry._build_agent = lambda _: Agent()
    return calls


def test_explicit_plan_executes_without_credentials_agent_or_network(specs):
    entry = ExtractionEntry()
    entry._build_agent = lambda _: pytest.fail('No model/SDK needed')
    with patch('requests.sessions.Session.request', side_effect=AssertionError('No network')):
        result = entry.extract(question='Sum all amounts', datasource_specs=specs,
            required_columns=['total'], declared_sql='SELECT SUM(amount) AS total FROM items')
    assert result['success'] and result['query_result_data']['data'] == [{'total': 12}]
    assert result['llm_total_tokens'] == 0 and result['cost'] == 0
    assert result['declared_plan_attempt']['status'] == 'executed'


def test_default_path_never_uses_declared_execution(specs):
    entry = ExtractionEntry()
    calls = fallback(entry)
    with patch('tableflow.extraction.core.declared_plan.try_declared_extraction', side_effect=AssertionError('Opt-in only')):
        result = entry.extract(question='Return ids', datasource_specs=specs)
    assert len(calls) == 1 and 'declared_plan_attempt' not in result


def test_repeated_required_names_do_not_require_invented_duplicate_outputs(specs):
    entry = ExtractionEntry()
    entry._build_agent = lambda _: pytest.fail('Repeated membership is not a missing column')
    result = entry.extract(question='Return ids', datasource_specs=specs,
                           required_columns=['id', 'id'], declared_sql='SELECT id FROM items')
    assert result['success'] and result['query_result_data']['columns'] == ['id']


@pytest.mark.parametrize('sql,status', [('SELECT * FROM missing', 'unsupported'),
    ('SELECT * FROM (SELECT amount FROM items)', 'missing_explicit_outputs'),
    ('SELECT id, CAST(\'bad\' AS INTEGER) AS amount FROM items', 'execution_failed')])
def test_bad_plan_falls_back_once_without_retrying_declared_sql(specs, sql, status):
    entry = ExtractionEntry()
    calls = fallback(entry)
    result = entry.extract(question='Return ids', datasource_specs=specs, required_columns=['id'], declared_sql=sql)
    assert result['success'] and len(calls) == 1
    assert result['declared_plan_attempt']['status'] == status
    assert calls[0]['question'] == 'Return ids'


def test_explicit_contract_failure_falls_back_without_dropping_rows(specs):
    entry = ExtractionEntry()
    calls = fallback(entry)
    result = entry.extract(question='Return ids', datasource_specs=specs, required_columns=['id'],
        declared_sql='SELECT 1 AS id FROM items', output_contract={'unique': [['id']]})
    assert result['success'] and len(calls) == 1
    assert result['declared_plan_attempt']['status'] == 'output_contract_violated'
    assert result['query_result_data']['row_count'] == 2


def test_valid_empty_result_is_not_invented_or_forced_nonempty(specs):
    entry = ExtractionEntry()
    entry._build_agent = lambda _: pytest.fail('An empty requested population can be valid')
    result = entry.extract(question='Ids above 100', datasource_specs=specs, required_columns=['id'],
                           declared_sql='SELECT id FROM items WHERE id > 100')
    assert result['success'] and result['query_result_data']['row_count'] == 0
