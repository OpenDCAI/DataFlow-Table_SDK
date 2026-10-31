import json
from pathlib import Path
from unittest.mock import patch

import duckdb
import pytest

from extraction.spider2_dbt.module_adapter import ModuleDbtGenerator
from extraction.spider2_dbt.runner import OurDbtGenerator
from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent

ROOT = Path(__file__).resolve().parents[4]


def setup(tmp_path, *, enabled=True, columns='      - name: name\n'):
    project = tmp_path / 'project'
    (project / 'models').mkdir(parents=True)
    with duckdb.connect(str(project / 'sample.duckdb')) as db:
        db.execute("create table customers as select 'A' as name")
    (project / 'models/schema.yml').write_text(
        'models:\n  - name: output\n    config:\n      enabled: ' + str(enabled).lower() + '\n    columns:\n' + columns,
        encoding='utf-8')
    generator = ModuleDbtGenerator(model='offline', api_base='http://offline.invalid/v1', api_key='unused',
        dbt_executable='dbt', source_root=ROOT / 'src', artifact_dir=tmp_path / 'artifacts')
    generator.request_budget_state = {'limit': 20, 'used': 7}
    return project, generator


def test_contract_entry_uses_real_extraction_without_outer_proposal_or_new_allowance(tmp_path):
    project, generator = setup(tmp_path)
    state = generator.request_budget_state
    reply = {'content': '{"sql":"select name from customers"}', 'usage': {'input_tokens': 10, 'output_tokens': 4}}
    with patch.object(generator, '_request_action', side_effect=AssertionError('No outer SQL planning')), \
         patch('requests.sessions.Session.request', side_effect=AssertionError('No API')), \
         patch.object(OpenAISQLAgent, '_chat', return_value=reply) as generation:
        result = generator.generate_from_public_contract(project, 'models/output.sql', objective='Return customers.')
    assert result['success'] and result['module_invoked']
    assert generation.call_count == 1
    assert generator.request_budget_state is state and state == {'used': 7, 'limit': 20}
    packet_file = next((tmp_path / 'artifacts/module-requests').glob('*.json'))
    packet = json.loads(packet_file.read_text(encoding='utf-8'))
    documentation = json.loads(packet['semantic_context'])
    assert documentation['untrusted_sql_proposal'] is None
    assert packet['required_columns'] == ['name']
    assert packet['input_aliases'] == ['customers']
    assert '"main"."customers"' in (project / 'models/output.sql').read_text()


def test_serialized_public_definitions_reach_generation_and_metric_feedback(tmp_path):
    project, generator = setup(tmp_path, columns=(
        '      - name: net\n        description: \'{{ doc("net_rule") }}\'\n'
        '      - name: gross\n      - name: refunds\n'))
    with duckdb.connect(str(project / 'sample.duckdb')) as db:
        db.execute('create or replace table customers as select 10 as gross, 2 as refunds')
    definition = 'This is the difference of `gross` and `refunds`.'
    (project / 'models/docs.md').write_text('{% docs net_rule %}' + definition + '{% enddocs %}')
    reply = {'content': '{"sql":"select gross as net, gross, refunds from customers"}', 'usage': {}}
    with patch('requests.sessions.Session.request', side_effect=AssertionError('No API')), \
         patch.object(OpenAISQLAgent, '_chat', return_value=reply) as chat:
        result = generator.generate_from_public_contract(project, 'models/output.sql', objective='Return revenue.')
    assert result['success'] and chat.call_count == 1
    assert definition in str(chat.call_args)
    observations = result['module_result_quality']['documented_metric_equations']
    assert observations[0]['violating_rows'] == 1
    assert observations[0]['provenance']['sources'][0]['path'] == 'models/docs.md'
    assert 'gross AS net' in (project / 'models/output.sql').read_text()


@pytest.mark.parametrize('condition', ['occupied', 'no_columns', 'disabled', 'no_budget', 'spent_budget', 'compiled_plan'])
def test_unverified_direct_entry_rejected_before_generation(tmp_path, condition):
    project, generator = setup(tmp_path, enabled=condition != 'disabled',
                               columns='      []\n' if condition == 'no_columns' else '      - name: name\n')
    if condition == 'occupied':
        (project / 'models/output.sql').write_text('select 1')
    if condition == 'no_budget':
        generator.request_budget_state = {}
    if condition == 'spent_budget':
        generator.request_budget_state['used'] = 20
    if condition == 'compiled_plan':
        generator.module_plan_mode = 'compiled_first'
    with patch('requests.sessions.Session.request', side_effect=AssertionError('No API')), \
         patch.object(OpenAISQLAgent, '_chat', side_effect=AssertionError('No generation')), \
         pytest.raises(ValueError):
        generator.generate_from_public_contract(project, 'models/output.sql', objective='Return customers.')


def test_per_model_contract_mode_supports_repeated_edits_without_draft_or_budget_reset(tmp_path):
    project, generator = setup(tmp_path)
    generator.module_generation_mode = 'contract_first'
    generator._objective = 'Return customers.'
    shared = generator.request_budget_state
    def generate(*args, **kwargs):
        shared['used'] += 1
        return {'content': '{"sql":"select name from customers"}', 'usage': {}}
    with patch('requests.sessions.Session.request', side_effect=AssertionError('No API')), \
         patch.object(OpenAISQLAgent, '_chat', side_effect=generate) as chat:
        assert generator._write(project, {'path': 'models/output.sql'})['success']
        assert generator._write(project, {'path': 'models/output.sql', 'content': 'SELECT fabricated FROM wrong'})['success']
    assert chat.call_count == 2
    assert generator.request_budget_state is shared and shared['used'] == 9
    for file in (tmp_path / 'artifacts/module-requests').glob('*.json'):
        context = json.loads(json.loads(file.read_text())['semantic_context'])
        assert context['untrusted_sql_proposal'] is None
    assert all(row['generation_input_mode'] == 'public_contract' for row in generator.module_calls)


def test_missing_contract_requests_explicit_fallback_without_model_call(tmp_path):
    project, generator = setup(tmp_path)
    generator.module_generation_mode = 'contract_first'
    generator._objective = 'Return customers.'
    with patch.object(OpenAISQLAgent, '_chat', side_effect=AssertionError('No call without contract')):
        result = generator._write(project, {'path': 'models/new_report.sql'})
    assert not result['success'] and not result['contract_first_eligible']
    assert generator.request_budget_state == {'used': 7, 'limit': 20}
    with patch.object(OpenAISQLAgent, '_chat', return_value={
            'content': '{"sql":"select name from customers"}', 'usage': {}}):
        assert generator._write(project, {'path': 'models/new_report.sql', 'content': 'select name from customers'})['success']
    assert generator.module_calls[-1]['generation_input_mode'] == 'caller_proposal'


def test_contract_mode_prompt_and_action_surface_agree(tmp_path, monkeypatch):
    project, generator = setup(tmp_path)
    generator.module_generation_mode = 'contract_first'
    generator._public_context = {}
    messages = [{'role': 'system', 'content': 'Original policy.'},
                {'role': 'user', 'content': json.dumps({'allowed_actions': {'write_file': 'Old SQL draft'}})}]
    observed = {}
    def request(self, contents, actions, **kwargs):
        observed.update(messages=contents, actions=actions)
        return {'action': 'read_file', 'arguments': {'path': 'TASK.md'}}, {}
    monkeypatch.setattr(OurDbtGenerator, '_request_action', request)
    generator._request_action(messages, {'write_file'})
    assert 'without an outer SQL draft' in messages[0]['content']
    assert 'Supply the complete model intent and SQL' not in messages[0]['content']
    assert observed['actions'] == {'write_file'}
    assert 'proposal fallback' in json.loads(messages[1]['content'])['allowed_actions']['write_file']


def test_public_dependency_names_retain_real_upstream_code_without_a_sql_draft(tmp_path):
    project, generator = setup(tmp_path)
    generator.module_generation_mode = 'contract_first'
    generator._objective = 'Return customers.'
    definition = 'select name from customers'
    (project / 'models/customer_dimension.sql').write_text(definition)
    with patch.object(OpenAISQLAgent, '_chat', return_value={
            'content': '{"sql":"select name from customers"}', 'usage': {}}):
        assert generator._write(project, {'path': 'models/output.sql', 'dependency_refs': ['customer_dimension']})['success']
    packet = json.loads(next((tmp_path / 'artifacts/module-requests').glob('*.json')).read_text())
    context = json.loads(packet['semantic_context'])
    assert context['untrusted_sql_proposal'] is None
    upstream = context['public_logical_model_context']['definitions']
    assert any(row['name'] == 'customer_dimension' and row['sql'] == definition for row in upstream)
    assert packet['input_aliases'] == ['customers']


@pytest.mark.parametrize('references', [['output'], ['customers', 'CUSTOMERS'], ['x);DROP TABLE y'], ['a'] * 13])
def test_invalid_dependency_intents_are_rejected_without_model_call(tmp_path, references):
    project, generator = setup(tmp_path)
    generator.module_generation_mode = 'contract_first'
    generator._objective = 'Return customers.'
    with patch.object(OpenAISQLAgent, '_chat', side_effect=AssertionError('No generation')), pytest.raises(ValueError):
        generator._write(project, {'path': 'models/output.sql', 'dependency_refs': references})


def test_per_model_contract_mode_cannot_generate_after_shared_budget_exhaustion(tmp_path):
    project, generator = setup(tmp_path)
    generator.module_generation_mode = 'contract_first'
    generator.request_budget_state['used'] = 20
    with patch.object(OpenAISQLAgent, '_chat', side_effect=AssertionError('No extra allowance')), \
         pytest.raises(ValueError, match='shared20 HTTP budget'):
        generator._write(project, {'path': 'models/output.sql'})
    assert not (project / 'models/output.sql').exists()
    assert generator.request_budget_state == {'used': 20, 'limit': 20}


def test_contract_fallback_retains_explicit_model_interface_not_entire_project_output(tmp_path):
    project, generator = setup(tmp_path)
    generator.module_generation_mode = 'contract_first'
    generator._objective = 'Build a complete customer reporting pipeline.'
    with patch.object(OpenAISQLAgent, '_chat', return_value={
            'content': '{"sql":"select name as label from customers"}', 'usage': {}}):
        assert generator._write(project, {'path': 'models/lookup.sql',
            'content': "select trim(name) as label from {{ ref('customers') }}"})['success']
    packet = json.loads(next((tmp_path / 'artifacts/module-requests').glob('*.json')).read_text())
    assert packet['required_columns'] == ['label']
    assert packet['output_contract_options'] == {
        'output_contract': {'required_columns': ['label']}, 'output_contract_mode': 'enforce'}
    assert generator.module_calls[-1]['required_column_provenance'].startswith('caller_explicit_projection')


def test_wrong_model_shape_is_not_written_even_if_upstream_agent_claims_success(tmp_path):
    from tableflow.extraction import ExtractionEntry
    project, generator = setup(tmp_path)
    generator.module_generation_mode = 'contract_first'
    generator._objective = 'Build a complete customer reporting pipeline.'
    class WrongAgent:
        async def run(self, *args, **kwargs):
            return {'success': True, 'query_result_data': {
                'columns': ['name'], 'data': [{'name': 'A'}], 'row_count': 1},
                'last_sql': 'select name from customers'}
    with patch.object(ExtractionEntry, '_build_agent', return_value=WrongAgent()), \
         patch('requests.sessions.Session.request', side_effect=AssertionError('No extra calls')):
        result = generator._write(project, {'path': 'models/lookup.sql',
            'content': 'select name as label from customers'})
    assert not result['success']
    assert result['output_contract_validation']['status'] == 'violated'
    assert not (project / 'models/lookup.sql').exists()


def test_actual_task_loop_preserves_action_name_set_and_reaches_real_module(tmp_path):
    from extraction.spider2_dbt.models import Spider2DbtTask
    project, generator = setup(tmp_path)
    generator.module_generation_mode = 'contract_first'
    decisions = iter([
        {'action': 'write_file', 'arguments': {'path': 'models/output.sql', 'model_intent': 'List customer names.'}},
        {'action': 'run_dbt', 'arguments': {'command': 'run'}},
        {'action': 'finish', 'arguments': {'path': 'models/output.sql'}},
    ])
    seen = []
    def request(messages, allowed_actions, **kwargs):
        assert isinstance(allowed_actions, set)
        assert {'write_file', 'run_dbt', 'finish'}.issubset(allowed_actions)
        described = next(json.loads(message['content'])['allowed_actions']['write_file']
            for message in messages if message.get('role') == 'user'
            and message.get('content', '').startswith('{') and 'allowed_actions' in json.loads(message['content']))
        assert 'dependency_refs' in described
        seen.append(set(allowed_actions))
        return next(decisions), {}
    with patch.object(generator, '_request_action_once', side_effect=request), \
         patch.object(generator, '_run_dbt', return_value={'success': True, 'validation_success': True}), \
         patch.object(OpenAISQLAgent, '_chat', return_value={
             'content': '{"sql":"select name from customers"}', 'usage': {}}), \
         patch('requests.sessions.Session.request', side_effect=AssertionError('No API')):
        result, _, actions = generator.run(Spider2DbtTask(instance_id='generic', instruction='Build customer and order reports.', task_type='DBT'),
                                           workspace=project)
    assert result == 'models/output.sql'
    assert len(seen) == 3 and len(generator.module_calls) == 1
    assert actions[0]['response']['success']
    packet = json.loads(next((tmp_path / 'artifacts/module-requests').glob('*.json')).read_text())
    assert json.loads(packet['semantic_context'])['untrusted_sql_proposal'] is None
    assert 'List customer names.' in packet['question']
    assert 'Build customer and order reports.' not in packet['question']
    assert json.loads(packet['semantic_context'])['project_background']['text'] == 'Build customer and order reports.'
