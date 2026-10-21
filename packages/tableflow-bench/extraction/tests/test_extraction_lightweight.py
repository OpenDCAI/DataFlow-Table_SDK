"""Offline integration checks: actual SDK execution with only model I/O mocked."""

import asyncio
import json
import sqlite3
from unittest.mock import patch

import pytest

from tableflow.extraction import ExtractionEntry
from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent
from tableflow.extraction.config import ExtractionConfig
from tableflow.extraction.core.native_engine import execute_native_sql
from tableflow_bench.extraction.hdrbench import (
    LEVEL_DIRS, build_datasource_specs, compare_result, load_case, run_one,
)


@pytest.fixture(autouse=True)
def forbid_network():
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Network disabled in offline smoke')):
        yield


def completion(sql):
    return {'content': json.dumps({'sql': sql}), 'usage': {
        'input_tokens': 20, 'output_tokens': 10, 'total_tokens': 30, 'cost': 0.0,
    }}


def csv_source(tmp_path):
    path = tmp_path / 'sales.csv'
    path.write_text('name,amount\nAda,10\nGrace,20\n', encoding='utf-8')
    return {'name': 'sales', 'type': 'csv', 'connection_config': {
        'file_path': str(path), 'table_name': 'sales',
    }}


def test_public_entry_hybrid_fast_path(tmp_path):
    spec = csv_source(tmp_path)
    entry = ExtractionEntry(base_savedir=str(tmp_path / 'out'), pipeline_mode='hybrid',
                            fast_api_base='http://offline.invalid', fast_api_key='offline-only')
    with patch.object(OpenAISQLAgent, '_chat', return_value=completion(
        'SELECT name, amount FROM sales WHERE amount >= 15 ORDER BY amount DESC'
    )):
        result = entry.extract(question='List sales with amount at least 15.',
                               datasource_specs=[spec], required_columns=['name', 'amount'])
    assert result['success'] is True
    assert result['query_result_data']['data'] == [{'name': 'Grace', 'amount': 20}]


def test_sqlite_join_uses_real_engine(tmp_path):
    path = tmp_path / 'shop.sqlite'
    with sqlite3.connect(path) as conn:
        conn.executescript("CREATE TABLE customers(id INTEGER, name TEXT);"
                           "CREATE TABLE orders(customer_id INTEGER, amount INTEGER);"
                           "INSERT INTO customers VALUES(1,'Ada'),(2,'Grace');"
                           "INSERT INTO orders VALUES(1,10),(1,15),(2,20);")
    specs = [{'name': name, 'type': 'sqlite', 'connection_config': {
        'database_path': str(path), 'table_name': name,
    }} for name in ['customers', 'orders']]
    result = execute_native_sql(specs, 'SELECT c.name, SUM(o.amount) AS total '
                                'FROM customers c JOIN orders o ON c.id=o.customer_id '
                                'GROUP BY c.name ORDER BY total DESC')
    assert result.to_dict(orient='records') == [{'name': 'Ada', 'total': 25}, {'name': 'Grace', 'total': 20}]


def test_direct_agent_receives_execution_error_and_repairs(tmp_path):
    agent = OpenAISQLAgent(ExtractionConfig(max_turns=2), api_base='http://offline.invalid', api_key='offline-only')
    responses = [completion('SELECT missing_column FROM sales'), completion('SELECT name, amount FROM sales')]
    with patch.object(agent, '_chat', side_effect=responses) as chat:
        result = agent.run(question='List sales.', datasource_specs=[csv_source(tmp_path)],
                           required_columns=['name', 'amount'])
    assert chat.call_count == 2
    assert result['success'] is True
    assert result['query_result_data']['row_count'] == 2
    assert 'failed' in chat.call_args.args[0][-1]['content'].lower()


@pytest.mark.parametrize('level', list(LEVEL_DIRS))
def test_hdrbench_pipeline_and_gold_isolation(tmp_path, level):
    variant = tmp_path / 'demo/variants/A'
    data = variant / LEVEL_DIRS[level]
    data.mkdir(parents=True)
    spec = csv_source(data)
    gold = variant / 'universe_l0'
    gold.mkdir(exist_ok=True)
    (gold / 'gold.csv').write_text('name,amount\nGrace,20\n', encoding='utf-8')
    (gold / 'gold.sql').write_text('-- scorer-only sentinel\nSELECT 999', encoding='utf-8')
    (variant / 'case_card.md').write_text('## Question\nList sales with amount at least 15.\n', encoding='utf-8')
    (variant / 'manifest_public.json').write_text(json.dumps({'deliverable_spec': {
        'required_columns': ['name', 'amount'],
    }}), encoding='utf-8')
    case = load_case(variant, level)
    specs = build_datasource_specs(case)
    assert len(specs) == 1
    assert specs[0]['connection_config']['file_path'] == spec['connection_config']['file_path']
    agent = OpenAISQLAgent(ExtractionConfig(max_turns=1), api_base='http://offline.invalid', api_key='offline-only')
    with patch.object(agent, '_chat', return_value=completion('SELECT name, amount FROM sales WHERE amount >= 15')) as chat:
        record = asyncio.run(run_one(case, agent, 10, 'openai'))
    assert record['success'] is True
    assert record['match_detail'] == 'exact_match'
    assert 'scorer-only sentinel' not in json.dumps(chat.call_args.args[0])
    assert 'SELECT 999' not in json.dumps(chat.call_args.args[0])


def test_hdrbench_scorer_rejects_incorrect_answer():
    result = compare_result([{'name': 'Ada'}], 'name\nGrace\n', {'required_columns': ['name']})
    assert result['match'] is False


def test_step_harness_is_available_offline():
    from tableflow_bench.extraction.bird_interact.step_budget import StepBudgetRegistry
    assert StepBudgetRegistry is not None
