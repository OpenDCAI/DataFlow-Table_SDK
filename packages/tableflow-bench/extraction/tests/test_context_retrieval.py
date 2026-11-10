"""Public context retrieval uses no labels or extra model requests."""

import hashlib
import json
from unittest.mock import patch

import pytest
import duckdb

from tableflow.extraction.core.context_retrieval import rank_context_documents
from extraction.spider2_dbt.module_adapter import public_project_context, ModuleDbtGenerator
from extraction.spider2_dbt.models import Spider2DbtTask
from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent
from pathlib import Path


@pytest.fixture(autouse=True)
def offline():
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Network forbidden')):
        yield


def document(name, description, **extra):
    return {'name': name, 'path': 'schema.yml', 'description': description, **extra}


def test_retrieval_uses_semantics_not_prefix_or_missing_file_status():
    docs = [document('noise_' + str(i), 'Unrelated billing information') for i in range(30)]
    docs += [document('user_report', 'Users with open and completed tasks',
                      has_implementation_in_starting_project=True),
             document('team_report', 'Teams with open and completed tasks')]
    packet = rank_context_documents('Open and completed tasks for users and teams', docs)
    assert {row['name'] for row in packet['documents']} == {'user_report', 'team_report'}
    assert packet == rank_context_documents('Open and completed tasks for users and teams', list(reversed(docs)))
    assert 'NOT a mandatory output contract' in packet['scope']


def test_no_evidence_disabled_and_hard_serialized_budget():
    docs = [document('revenue', 'Revenue report ' + 'x' * 400),
            document('revenue_2', 'Revenue report', declared_disabled=True)]
    assert not rank_context_documents('birth date', docs)['documents']
    assert not rank_context_documents('revenue', docs, maximum_characters=20)['documents']
    result = rank_context_documents('revenue', docs)
    assert len(result['documents']) == 1
    assert result['encoded_characters'] == len(json.dumps(result['documents'], ensure_ascii=False))
    assert rank_context_documents('revenue', docs, maximum_documents=0)['documents'] == []
    with pytest.raises(ValueError):
        rank_context_documents('revenue', docs, maximum_characters=1)


def test_context_replacement_keeps_schema_inventory_and_original_files(tmp_path):
    models = tmp_path / 'models'
    models.mkdir()
    path = models / 'schema.yml'
    path.write_text('# ' + 'irrelevant ' * 300 + '\nmodels:\n'
        '- name: team_report\n  description: Open tasks for teams\n'
        '- name: user_report\n  description: Open tasks for users\n')
    original = path.read_bytes()
    preparation = {'source_columns': [{'schema': 'main', 'table': 'users', 'column': 'id', 'type': 'INTEGER'}]}
    prefix = public_project_context(tmp_path, preparation)
    relevant = public_project_context(tmp_path, preparation,
        objective='Open tasks for teams and users', context_mode='task_relevant')
    assert relevant['source_schema'] == prefix['source_schema']
    assert relevant['public_file_inventory'] == prefix['public_file_inventory']
    assert relevant['context_budget_used'] <= 12000
    assert {row['name'] for row in relevant['relevant_public_descriptions']['documents']} == {'team_report', 'user_report'}
    assert all(row['source_sha256'] == hashlib.sha256(original).hexdigest()
               for row in relevant['relevant_public_descriptions']['documents'])
    assert path.read_bytes() == original
    assert 'relevant_public_descriptions' not in prefix


def test_small_budget_and_bad_yaml_stay_explicit_without_network(tmp_path):
    (tmp_path / 'broken.yml').write_text('models: [')
    context = public_project_context(tmp_path, {}, objective='tasks', context_mode='task_relevant', max_characters=50)
    assert context['context_budget_used'] <= 50
    assert context['unparsed_context_metadata'] == ['broken.yml']
    assert context['relevant_public_descriptions']['documents'] == []
    with pytest.raises(ValueError):
        public_project_context(tmp_path, {}, context_mode='guess')


def test_raw_ref_binding_is_not_a_business_model_implementation(tmp_path):
    models = tmp_path / 'models'
    bindings = models / '_tableflow_source_bindings'
    bindings.mkdir(parents=True)
    (bindings / 'team_report.sql').write_text('select * from main.team_report', encoding='utf-8')
    (models / 'user_report.py').write_text('def model(dbt, session): pass', encoding='utf-8')
    (models / 'schema.yml').write_text('models:\n'
        '- name: team_report\n  description: Open tasks for teams\n'
        '- name: user_report\n  description: Open tasks for users\n', encoding='utf-8')
    context = public_project_context(tmp_path, {}, objective='Open tasks for teams and users',
                                     context_mode='task_relevant')
    rows = {row['name']: row for row in context['relevant_public_descriptions']['documents']}
    assert not rows['team_report']['has_implementation_in_starting_project']
    assert rows['user_report']['has_implementation_in_starting_project']
    assert context['context_budget_used'] <= 12000
    assert 'models/_tableflow_source_bindings/team_report.sql' in context['public_file_inventory']


def test_retrieval_is_advisory_not_a_requirement_to_build_all_missing_models(tmp_path):
    models = tmp_path / 'models'
    models.mkdir()
    (models / 'schema.yml').write_text('models:\n'
        '- name: discounts\n  description: Discount code metrics\n'
        '- name: customer_report\n  description: Lifetime customer billing\n', encoding='utf-8')
    context = public_project_context(tmp_path, {}, objective='Discount code metrics', context_mode='task_relevant')
    docs = context['relevant_public_descriptions']
    assert [row['name'] for row in docs['documents']] == ['discounts']
    assert not docs['documents'][0]['has_implementation_in_starting_project']
    assert 'NOT a mandatory output contract' in docs['scope']


def test_complete_public_interface_or_explicit_omission_within_same_budget():
    columns = ['metric_' + str(index) for index in range(40)]
    row = document('discount_metrics', 'Discount code metrics', declared_columns=columns)
    full = rank_context_documents('Discount code metrics', [row])
    assert full['documents'][0]['declared_columns'] == columns
    assert not full['documents'][0]['declared_columns_omitted']
    small = rank_context_documents('Discount code metrics', [row], maximum_characters=600)
    assert small['documents'][0]['declared_columns'] == []
    assert small['documents'][0]['declared_column_count'] == 40
    assert small['documents'][0]['declared_columns_omitted']
    assert small['encoded_characters'] <= 600
    with pytest.raises(ValueError, match='explicit public string names'):
        rank_context_documents('Discount code metrics', [{**row, 'declared_columns': [7]}])


@pytest.mark.parametrize('generation_mode', ['proposal', 'contract_first'])
def test_actual_loop_hands_public_target_identity_to_planner_and_real_entry(tmp_path, generation_mode):
    project = tmp_path / 'project'
    models = project / 'models'
    models.mkdir(parents=True)
    (models / 'schema.yml').write_text('# ' + 'irrelevant ' * 300 + '\nmodels:\n'
        '- name: discount_metrics\n  description: Discount code metrics\n'
        '  columns:\n    - name: name\n', encoding='utf-8')
    with duckdb.connect(str(project / 'sample.duckdb')) as db:
        db.execute("create table customers as select 'A' as name")
    generator = ModuleDbtGenerator(model='offline', api_base='http://offline.invalid/v1', api_key='unused',
        dbt_executable='dbt', source_root=Path(__file__).resolve().parents[4] / 'src', artifact_dir=tmp_path / 'artifacts',
        module_context_mode='task_relevant', module_generation_mode=generation_mode, completion_grace_turns=0)
    generator.request_budget_state = {'limit': 20, 'used': 0}
    arguments = {'path': 'models/discount_metrics.sql'}
    arguments.update({'model_intent': 'List discount names.'} if generation_mode == 'contract_first'
                     else {'content': 'select name from customers'})
    decisions = iter([
        {'action': 'write_file', 'arguments': arguments},
        {'action': 'run_dbt', 'arguments': {'command': 'run'}},
        {'action': 'finish', 'arguments': {'path': 'models/discount_metrics.sql'}},
    ])
    observed = []
    def request(messages, actions, **kwargs):
        packet = next(json.loads(message['content'].split('\n', 1)[1])
                      for message in messages if message.get('content', '').startswith('Batched public project inspection:'))
        assert packet['context_budget_used'] <= 12000
        evidence = packet['relevant_public_descriptions']
        assert [row['name'] for row in evidence['documents']] == ['discount_metrics']
        assert not evidence['documents'][0]['has_implementation_in_starting_project']
        assert evidence['documents'][0]['declared_columns'] == ['name']
        assert not evidence['documents'][0]['declared_columns_omitted']
        assert 'NOT a mandatory output contract' in evidence['scope']
        assert isinstance(actions, set)
        observed.append(packet)
        return next(decisions), {}
    with patch.object(generator, '_request_action_once', side_effect=request), \
         patch.object(generator, '_run_dbt', return_value={'success': True, 'validation_success': True}), \
         patch.object(OpenAISQLAgent, '_chat', return_value={
             'content': '{"sql":"select name from customers"}', 'usage': {}}) as chat:
        result, _, actions = generator.run(Spider2DbtTask(instance_id='generic',
            instruction='Generate discount code metrics.', task_type='DBT'), workspace=project)
    assert result == 'models/discount_metrics.sql'
    assert len(observed) == 3 and chat.call_count == 1
    assert len(generator.module_calls) == 1 and actions[0]['response']['module_invoked']
    assert generator.runtime_metadata['public_context_policy']['effective_mode'] == 'task_relevant'
    assert generator.request_budget_state == {'limit': 20, 'used': 0}
    packet = json.loads(next((tmp_path / 'artifacts/module-requests').glob('*.json')).read_text(encoding='utf-8'))
    proposal = json.loads(packet['semantic_context'])['untrusted_sql_proposal']
    assert (proposal is None) == (generation_mode == 'contract_first')
