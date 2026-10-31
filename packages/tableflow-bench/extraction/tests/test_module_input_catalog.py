"""The real inner module may reconsider a caller's primary input, without extra calls."""

import json
from pathlib import Path
from unittest.mock import patch

import duckdb
import pytest

from extraction.spider2_dbt.module_adapter import ModuleDbtGenerator, candidate_input_plans
from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent

ROOT = Path(__file__).resolve().parents[4]


@pytest.fixture
def workspace(tmp_path):
    root = tmp_path / 'project'
    (root / 'models').mkdir(parents=True)
    with duckdb.connect(str(root / 'sample.duckdb')) as db:
        db.execute("CREATE TABLE customers AS SELECT i AS id,'Person '||i AS name FROM range(3) t(i)")
        db.execute('CREATE TABLE orders AS SELECT 1 AS customer_id')
    (root / 'models/paying.sql').write_text('SELECT c.* FROM customers c WHERE EXISTS '
        '(SELECT 1 FROM orders o WHERE o.customer_id=c.id)')
    return root


def agent(profile='enhanced', mode='logical_catalog'):
    result = ModuleDbtGenerator(model='offline', api_base='http://offline.invalid/v1', api_key='offline',
        dbt_executable='dbt', source_root=ROOT / 'src', profile=profile, module_input_mode=mode)
    result._objective = 'List paying customers.'
    return result


def context(messages):
    return json.JSONDecoder().raw_decode(messages[1]['content'].split('Schema context JSON:\n', 1)[1])[0]


def test_inner_entry_can_choose_a_public_alternative_the_outer_proposal_omits(workspace):
    generator = agent()

    def chat(messages, **kwargs):
        packet = context(messages)
        assert {row['name'] for row in packet['tables']} == {'customers', 'paying'}
        docs = json.loads(packet['semantic_context'])
        assert docs['optional_input_candidates']['documents'][0]['name'] == 'paying'
        assert len(json.dumps(docs['optional_input_candidates']['documents'], ensure_ascii=False)) <= 2000
        assert 'untrusted_sql_proposal' in docs and 'optional' in docs['candidate_scope'].lower()
        return {'content': '{"sql":"SELECT name FROM paying"}', 'usage': {}}

    with patch('requests.sessions.Session.request', side_effect=AssertionError('No network')), \
            patch.object(OpenAISQLAgent, '_chat', side_effect=chat) as model:
        result = generator._write(workspace, {'path': 'models/report.sql',
            'content': "SELECT name FROM {{ ref('customers') }}"})
    assert result['success'] and model.call_count == 1
    sql = (workspace / 'models/report.sql').read_text()
    assert 'read_parquet' not in sql.lower()
    with duckdb.connect(str(workspace / 'sample.duckdb'), read_only=True) as db:
        assert db.execute(sql).fetchall() == [('Person 1',)]
        assert db.execute('SELECT count(*) FROM customers').fetchone()[0] == 3
    assert generator.module_calls[0]['input_scope']['input_catalog']['selected_candidates'] == ['paying']


@pytest.mark.parametrize('profile,mode', [('enhanced', 'logical'), ('control', 'logical_catalog')])
def test_existing_and_control_routes_do_not_add_candidates(workspace, profile, mode):
    generator = agent(profile, mode)

    def chat(messages, **kwargs):
        packet = context(messages)
        assert 'paying' not in {row['name'] for row in packet['tables']}
        assert 'optional_input_candidates' not in json.loads(packet['semantic_context'])
        return {'content': '{"sql":"SELECT name FROM customers"}', 'usage': {}}

    with patch('requests.sessions.Session.request', side_effect=AssertionError('No network')), \
            patch.object(OpenAISQLAgent, '_chat', side_effect=chat) as model:
        assert generator._write(workspace, {'path': 'models/report.sql',
            'content': "SELECT name FROM {{ ref('customers') }}"})['success']
    assert model.call_count == 1


def test_native_module_can_keep_original_input_without_forced_filtering(workspace):
    generator = agent()
    with patch('requests.sessions.Session.request', side_effect=AssertionError('No network')), \
            patch.object(OpenAISQLAgent, '_chat', return_value={'content': '{"sql":"SELECT name FROM customers"}',
                                                             'usage': {}}) as model:
        result = generator._write(workspace, {'path': 'models/report.sql',
            'content': "SELECT name FROM {{ ref('customers') }}"})
    assert result['success'] and model.call_count == 1
    with duckdb.connect(str(workspace / 'sample.duckdb'), read_only=True) as db:
        assert len(db.execute((workspace / 'models/report.sql').read_text()).fetchall()) == 3


def test_known_generated_models_are_not_executed_as_discovery_inputs(workspace):
    base = {'definitions': [], 'requested_inputs': ['customers']}
    definitions, selected, _ = candidate_input_plans(workspace, 'Find paying customers.',
        {'customers': ('main', 'customers'), 'orders': ('main', 'orders')}, base,
        model_name='report', cli_vars={}, excluded_model_names=['PAYING'])
    assert selected == [] and definitions == []


def test_self_candidate_is_excluded_case_insensitively(workspace):
    definitions, selected, _ = candidate_input_plans(workspace, 'Find paying customers.',
        {'customers': ('main', 'customers'), 'orders': ('main', 'orders')},
        {'definitions': [], 'requested_inputs': ['customers']}, model_name='PAYING', cli_vars={})
    assert selected == [] and definitions == []
