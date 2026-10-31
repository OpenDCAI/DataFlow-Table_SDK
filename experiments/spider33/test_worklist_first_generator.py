"""Actual Entry and action-loop proof, without real models, scorer or network."""

import json
from pathlib import Path
from unittest.mock import patch

import duckdb
import pytest

from extraction.spider2_dbt.models import Spider2DbtTask
from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent
from worklist_first_generator import WorklistFirstGenerator


def setup(tmp_path, *, model_count=2):
    project = tmp_path / 'project'
    (project / 'models').mkdir(parents=True)
    (project / 'dbt_project.yml').write_text('name: sample\nversion: 1\n')
    (project / 'models/schema.yml').write_text('models:\n' + ''.join(
        f'- name: report_{i}\n  description: Customer names\n  columns:\n    - name: name\n'
        for i in range(model_count)))
    with duckdb.connect(str(project / 'sample.duckdb')) as db:
        db.execute("create table customers as select 'A' as name")
    generator = WorklistFirstGenerator(model='offline', api_base='http://offline.invalid/v1', api_key='unused',
        dbt_executable='dbt', source_root=Path(__file__).resolve().parents[2] / 'src',
        artifact_dir=tmp_path / 'artifacts', module_generation_mode='contract_first',
        module_context_mode='task_relevant', max_turns=20, completion_grace_turns=0, transport_retries=0)
    generator.request_budget_state = {'used': 0, 'limit': 20}
    task = Spider2DbtTask(instance_id='generic', instruction='Build customer reports.', task_type='DBT')
    return project, generator, task


def test_whole_worklist_reaches_real_entry_before_one_normal_verification_request(tmp_path):
    project, generator, task = setup(tmp_path)
    state = generator.request_budget_state
    observed = []
    def verify(messages, allowed_actions, **kwargs):
        assert len(generator.module_calls) == 2
        assert all((project / f'models/report_{i}.sql').exists() for i in range(2))
        assert 'finish' in allowed_actions
        receipt = next(message['content'] for message in messages
                       if message.get('content', '').startswith('Public-worklist bootstrap receipt:'))
        assert 'verify_materialized_models' in receipt
        observed.append(receipt)
        return {'action': 'finish', 'arguments': {'path': 'models/report_0.sql'}}, {}
    with patch('requests.sessions.Session.request', side_effect=AssertionError('No HTTP')), \
         patch.object(OpenAISQLAgent, '_chat', return_value={
             'content': '{"sql":"select name from customers"}', 'usage': {}}) as chat, \
         patch.object(generator, '_request_action_once', side_effect=verify) as planner, \
         patch.object(generator, '_run_dbt', return_value={'success': True, 'validation_success': True}):
        result, _, history = generator.run(task, workspace=project)
    assert result == 'models/report_0.sql'
    assert chat.call_count == 2 and planner.call_count == 1
    assert [row['action'] for row in history] == ['write_file', 'write_file', 'run_dbt']
    assert state is generator.request_budget_state and state == {'used': 0, 'limit': 20}
    assert generator.runtime_metadata['public_worklist']['static_actions'] == 3
    assert generator.runtime_metadata['public_worklist']['execution_enabled']
    packets = list((tmp_path / 'artifacts/module-requests').glob('*.json'))
    assert len(packets) == 2
    assert all(json.loads(json.loads(path.read_text())['semantic_context'])['untrusted_sql_proposal'] is None
               for path in packets)


def test_failed_first_module_hands_over_without_static_retry_or_budget_reset(tmp_path):
    project, generator, task = setup(tmp_path)
    state = generator.request_budget_state
    state['used'] = 4
    seen = []
    def verify(messages, allowed_actions, **kwargs):
        assert generator.request_budget_state is state and state['used'] == 4
        seen.append(messages)
        assert any('bootstrap_tool_failed_or_unverified' in message.get('content', '') for message in messages)
        raise RuntimeError('Offline handoff observed')
    with patch('requests.sessions.Session.request', side_effect=AssertionError('No HTTP')), \
         patch.object(generator, '_write', return_value={'success': False, 'error': 'Missing public input'}) as write, \
         patch.object(generator, '_request_action_once', side_effect=verify), \
         pytest.raises(RuntimeError, match='Offline handoff observed'):
        generator.run(task, workspace=project)
    assert write.call_count == 1 and len(seen) == 1
    assert generator.request_budget_state is state
    assert not (project / 'models/report_1.sql').exists()


def test_unsupported_large_worklist_uses_normal_planner_without_static_edits(tmp_path):
    project, generator, task = setup(tmp_path, model_count=5)
    with patch('requests.sessions.Session.request', side_effect=AssertionError('No HTTP')), \
         patch.object(generator, '_write', side_effect=AssertionError('No static writes')), \
         patch.object(generator, '_request_action_once', side_effect=RuntimeError('Regular planner')) as planner, \
         pytest.raises(RuntimeError, match='Regular planner'):
        generator.run(task, workspace=project)
    assert planner.call_count == 1
    assert generator.runtime_metadata['public_worklist']['reason'] == 'whole_missing_set_exceeds_budget'
    assert not generator.runtime_metadata['public_worklist']['execution_enabled']


def test_free_bootstrap_does_not_reduce_the_same_twenty_actual_call_allowance(tmp_path):
    project, generator, task = setup(tmp_path)
    state = generator.request_budget_state
    def native(*args, **kwargs):
        state['used'] += 1  # Simulate the real common transport boundary.
        return {'content': '{"sql":"select name from customers"}', 'usage': {}}
    def verify(messages, allowed_actions, **kwargs):
        assert state['used'] < 20
        state['used'] += 1
        if state['used'] == 20:
            return {'action': 'finish', 'arguments': {'path': 'models/report_0.sql'}}, {}
        return {'action': 'read_file', 'arguments': {'path': 'models/schema.yml'}}, {}
    with patch('requests.sessions.Session.request', side_effect=AssertionError('No HTTP')), \
         patch.object(OpenAISQLAgent, '_chat', side_effect=native) as native_calls, \
         patch.object(generator, '_request_action_once', side_effect=verify) as planner, \
         patch.object(generator, '_run_dbt', return_value={'success': True, 'validation_success': True}):
        result, _, _ = generator.run(task, workspace=project)
    assert result == 'models/report_0.sql'
    assert native_calls.call_count == 2 and planner.call_count == 18
    assert generator.max_turns == 20 and state == {'used': 20, 'limit': 20}
