"""Actual public entry consumes prepared inputs; generated SQL remains portable."""

import json
from pathlib import Path
from unittest.mock import patch

import duckdb
import pytest

from extraction.spider2_dbt.module_adapter import ModuleDbtGenerator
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


def generator(profile='enhanced'):
    agent = ModuleDbtGenerator(model='offline', api_base='http://offline.invalid/v1', api_key='offline',
        dbt_executable='dbt', source_root=ROOT / 'src', profile=profile, module_input_mode='logical')
    agent._objective = 'List the names of paying customers.'
    return agent


def test_input_membership_is_preserved_by_real_entry_and_portable_sql(workspace):
    agent = generator()
    (workspace / 'models/broken.yml').write_text('models: [')

    def chat(messages, **kwargs):
        packet = json.JSONDecoder().raw_decode(messages[1]['content'].split('Schema context JSON:\n', 1)[1])[0]
        assert [table['name'] for table in packet['tables']] == ['paying']
        assert 'already computed' in messages[1]['content']
        documentation = json.loads(packet['semantic_context'])
        assert documentation['source_bindings']['paying'] == ['main', 'paying']
        assert documentation['provided_upstream_inputs'] == ['paying']
        diagnostics = documentation['public_logical_model_context']['public_unparsed_metadata']
        assert diagnostics[0]['path'] == 'models/broken.yml'
        assert diagnostics[0]['yaml'] == 'models: ['
        return {'content': '{"sql":"SELECT name FROM paying ORDER BY name"}', 'usage': {}}

    with patch('requests.sessions.Session.request', side_effect=AssertionError('No network')), \
            patch.object(OpenAISQLAgent, '_chat', side_effect=chat) as model:
        result = agent._write(workspace, {'path': 'models/report.sql',
            'content': "SELECT name FROM {{ ref('paying') }}"})
    assert result['success'] and model.call_count == 1
    sql = (workspace / 'models/report.sql').read_text()
    assert 'read_parquet' not in sql.lower()
    with duckdb.connect(str(workspace / 'sample.duckdb'), read_only=True) as db:
        assert db.execute(sql).fetchall() == [('Person 1',)]
        assert db.execute('SELECT count(*) FROM customers').fetchone()[0] == 3
    log = agent.module_calls[0]
    assert log['input_scope']['effective_mode'] == 'logical'
    assert log['input_scope']['evidence'][0]['roundtrip_mismatches'] == 0
    assert len(log['source_bridge']) == 2


@pytest.mark.parametrize('profile,override', [('enhanced', 'all'), ('control', None)])
def test_all_sources_remain_available_with_opt_out_or_in_control(workspace, profile, override):
    agent = generator(profile)
    arguments = {'path': 'models/report.sql', 'content': "SELECT name FROM {{ ref('paying') }}"}
    if override:
        arguments['input_scope'] = override

    def chat(messages, **kwargs):
        packet = json.JSONDecoder().raw_decode(messages[1]['content'].split('Schema context JSON:\n', 1)[1])[0]
        assert {row['name'] for row in packet['tables']} == {'customers', 'orders'}
        return {'content': '{"sql":"SELECT name FROM customers"}', 'usage': {}}

    with patch('requests.sessions.Session.request', side_effect=AssertionError('No network')), \
            patch.object(OpenAISQLAgent, '_chat', side_effect=chat) as model:
        result = agent._write(workspace, arguments)
    assert result['success'] and model.call_count == 1
    assert agent.module_calls[0]['input_scope']['effective_mode'] == 'all'


def test_unsupported_upstream_plan_falls_back_before_any_extra_model_call(workspace):
    (workspace / 'models/paying.sql').write_text("SELECT * FROM {{ ref('paying') }}")
    agent = generator()
    with patch('requests.sessions.Session.request', side_effect=AssertionError('No network')), \
            patch.object(OpenAISQLAgent, '_chat', return_value={'content': '{"sql":"SELECT name FROM customers"}',
                                                              'usage': {}}) as model:
        result = agent._write(workspace, {'path': 'models/report.sql',
            'content': "SELECT name FROM {{ ref('paying') }}"})
    assert result['success'] and model.call_count == 1
    assert agent.module_calls[0]['input_scope']['effective_mode'] == 'all'
    assert agent.module_calls[0]['input_scope']['plan_status'] == 'unsupported'


@pytest.mark.parametrize('override', [None, 'logical'])
def test_contract_first_can_prepare_named_inputs_without_a_sql_draft(workspace, override):
    agent = ModuleDbtGenerator(model='offline', api_base='http://offline.invalid/v1', api_key='offline',
        dbt_executable='dbt', source_root=ROOT / 'src', profile='enhanced', module_input_mode='logical',
        module_generation_mode='contract_first', agent_mode='project_actions')
    agent._objective = 'List the names of paying customers.'
    agent.request_budget_state = {'limit': 20, 'used': 0}
    (workspace / 'models/report.yml').write_text('models:\n- name: report\n  columns:\n  - name: name\n')

    def chat(messages, **kwargs):
        packet = json.JSONDecoder().raw_decode(messages[1]['content'].split('Schema context JSON:\n', 1)[1])[0]
        assert [table['name'] for table in packet['tables']] == ['paying']
        context = json.loads(packet['semantic_context'])
        assert context['untrusted_sql_proposal'] is None
        assert context['provided_upstream_inputs'] == ['paying']
        return {'content': '{"sql":"SELECT name FROM paying ORDER BY name"}', 'usage': {}}

    with patch('requests.sessions.Session.request', side_effect=AssertionError('No network')), \
            patch.object(OpenAISQLAgent, '_chat', side_effect=chat) as model:
        arguments = {'path': 'models/report.sql', 'model_intent': 'Paying customer names.', 'dependency_refs': ['paying']}
        if override:
            arguments['input_scope'] = override
        result = agent._write(workspace, arguments)
    assert result['success'] and model.call_count == 1
    assert agent.module_calls[0]['input_scope']['effective_mode'] == 'logical'
    with duckdb.connect(str(workspace / 'sample.duckdb'), read_only=True) as db:
        assert db.execute((workspace / 'models/report.sql').read_text()).fetchall() == [('Person 1',)]


@pytest.mark.parametrize('references', [None, [], ['missing'], ['paying', 'PAYING'], ['paying; DROP TABLE customers']])
def test_named_input_plans_abstain_without_an_unambiguous_explicit_set(references):
    from extraction.spider2_dbt.public_inputs import build_public_input_plan
    plan = build_public_input_plan(None, {'customers': ('main', 'customers')}, {}, requested_inputs=references)
    assert plan['status'] == 'unsupported'


def test_explicit_named_plan_must_not_compete_with_a_different_proposal():
    from extraction.spider2_dbt.public_inputs import build_public_input_plan
    plan = build_public_input_plan('SELECT * FROM customers', {'customers': ('main', 'customers')}, {},
                                  requested_inputs=['customers'])
    assert plan['status'] == 'unsupported'
