import json
from unittest.mock import patch

import pytest
import yaml
import duckdb

from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent
from test_worklist_first_generator import setup
from worklist_public_output_contracts import PublicOutputContractWorklistGenerator


def configure(tmp_path, *, warning=False):
    project, generator, task = setup(tmp_path)
    schema = project / 'models/schema.yml'
    data = yaml.safe_load(schema.read_text())
    for model in data['models']:
        model['columns'][0]['tests'] = [{'unique': {'severity': 'warn'}}] if warning else ['not_null', 'unique']
    schema.write_text(yaml.safe_dump(data))
    generator.__class__ = PublicOutputContractWorklistGenerator
    return project, generator, task


def test_actual_entry_receives_contract_without_extra_planner_or_model_calls(tmp_path):
    project, generator, task = configure(tmp_path)
    state = generator.request_budget_state
    caller_contracts = generator.module_output_contracts
    with (patch('requests.sessions.Session.request', side_effect=AssertionError('No HTTP')),
          patch.object(OpenAISQLAgent, '_chat', return_value={
              'content': '{"sql":"select name from customers"}', 'usage': {}}) as native,
          patch.object(generator, '_request_action_once', return_value=(
              {'action': 'finish', 'arguments': {'path': 'models/report_0.sql'}}, {})) as planner,
          patch.object(generator, '_run_dbt', return_value={'success': True, 'validation_success': True})):
        generator.run(task, workspace=project)
    assert native.call_count == 2 and planner.call_count == 1
    assert state is generator.request_budget_state and state['limit'] == 20
    assert generator.module_output_contracts is caller_contracts and not caller_contracts
    packets = [json.loads(file.read_text()) for file in (tmp_path / 'artifacts/module-requests').glob('*.json')]
    assert len(packets) == 2
    assert all(packet['output_contract_options']['output_contract']['unique'] == [['name']] for packet in packets)
    assert all(packet['output_contract_options']['output_contract_mode'] == 'enforce' for packet in packets)


def test_duplicate_result_reaches_repair_handoff_not_blind_deduplication(tmp_path):
    project, generator, task = configure(tmp_path)
    def handoff(messages, allowed_actions, **kwargs):
        assert any('bootstrap_tool_failed_or_unverified' in message.get('content', '') for message in messages)
        events = [json.loads(message['content'].split('\n', 1)[1]) for message in messages
                  if message.get('content', '').startswith('Tool result:\n')]
        rejected = [event['response']['output_contract_repair_evidence'] for event in events
                    if event.get('response', {}).get('output_contract_repair_evidence')]
        assert rejected and 'union all' in rejected[0]['candidate_sql']
        assert rejected[0]['validation']['violations'][0]['kind'] == 'unique'
        assert rejected[0]['model_calls'] == 0 and not rejected[0]['accepted_for_delivery']
        assert not (project / 'models/report_0.sql').exists()
        raise RuntimeError('Observed public contract failure handoff')
    with (patch('requests.sessions.Session.request', side_effect=AssertionError('No HTTP')),
          patch.object(OpenAISQLAgent, '_chat', return_value={
              'content': '{"sql":"select name from customers union all select name from customers"}', 'usage': {}}) as native,
          patch.object(generator, '_request_action_once', side_effect=handoff),
          pytest.raises(RuntimeError, match='Observed public contract failure')):
        generator.run(task, workspace=project)
    assert native.call_count == 1
    assert not generator.module_output_contracts
    assert not (project / 'models/report_1.sql').exists()


def test_warning_constraint_is_not_hardened_into_a_rejection(tmp_path):
    project, generator, task = configure(tmp_path, warning=True)
    with (patch('requests.sessions.Session.request', side_effect=AssertionError('No HTTP')),
          patch.object(OpenAISQLAgent, '_chat', return_value={
              'content': '{"sql":"select name from customers union all select name from customers"}', 'usage': {}}),
          patch.object(generator, '_request_action_once', return_value=(
              {'action': 'finish', 'arguments': {'path': 'models/report_0.sql'}}, {})),
          patch.object(generator, '_run_dbt', return_value={'success': True, 'validation_success': True})):
        generator.run(task, workspace=project)
    assert (project / 'models/report_0.sql').exists()
    assert not generator.module_output_contracts


def test_constraint_checks_all_rows_not_only_the_prompt_preview(tmp_path):
    project, generator, task = configure(tmp_path)
    with duckdb.connect(str(project / 'sample.duckdb')) as database:
        database.execute('DELETE FROM customers')
        database.execute("INSERT INTO customers SELECT printf('N%05d', range) FROM range(2000)")
        database.execute("INSERT INTO customers VALUES('N01999')")
    def handoff(messages, allowed_actions, **kwargs):
        assert not (project / 'models/report_0.sql').exists()
        assert any('Explicit output contract was not verified' in message.get('content', '') for message in messages)
        raise RuntimeError('Full-result duplicate detected')
    with (patch('requests.sessions.Session.request', side_effect=AssertionError('No HTTP')),
          patch.object(OpenAISQLAgent, '_chat', return_value={
              'content': '{"sql":"select name from customers"}', 'usage': {}}) as native,
          patch.object(generator, '_request_action_once', side_effect=handoff),
          pytest.raises(RuntimeError, match='Full-result duplicate detected')):
        generator.run(task, workspace=project)
    assert native.call_count == 1
    assert not generator.module_output_contracts
