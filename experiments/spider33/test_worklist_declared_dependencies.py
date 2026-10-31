import json
from unittest.mock import patch

import pytest

from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent
from test_worklist_first_generator import setup
from worklist_declared_dependencies import DeclaredDependenciesWorklistGenerator


def configure(tmp_path, *, ambiguous=False, reference_field='refs'):
    import yaml
    project, generator, task = setup(tmp_path)
    schema = project / 'models/schema.yml'
    metadata = yaml.safe_load(schema.read_text())
    for row in metadata['models']:
        row[reference_field] = [{'name': 'customer_dimension'}]
    schema.write_text(yaml.safe_dump(metadata))
    (project / 'models/customer_dimension.sql').write_text('select name from customers')
    if ambiguous:
        duplicate = project / 'dbt_packages/plugin/models'
        duplicate.mkdir(parents=True)
        (duplicate / 'customer_dimension.sql').write_text('select name from customers where false')
    generator.__class__ = DeclaredDependenciesWorklistGenerator
    return project, generator, task


@pytest.mark.parametrize('reference_field', ['refs', 'ref'])
def test_full_action_loop_passes_exact_public_definition_to_real_entry(tmp_path, reference_field):
    project, generator, task = configure(tmp_path, reference_field=reference_field)
    state = generator.request_budget_state
    def verify(messages, allowed_actions, **kwargs):
        assert len(generator.module_calls) == 2
        assert state is generator.request_budget_state and state['limit'] == 20
        return {'action': 'finish', 'arguments': {'path': 'models/report_0.sql'}}, {}
    with (patch('requests.sessions.Session.request', side_effect=AssertionError('No HTTP')),
         patch.object(OpenAISQLAgent, '_chat', return_value={
             'content': '{"sql":"select name from customers"}', 'usage': {}}) as native,
         patch.object(generator, '_request_action_once', side_effect=verify) as planner,
         patch.object(generator, '_run_dbt', return_value={'success': True, 'validation_success': True})):
        result, _, history = generator.run(task, workspace=project)
    assert result == 'models/report_0.sql'
    assert native.call_count == 2 and planner.call_count == 1
    assert [row['action'] for row in history] == ['write_file', 'write_file', 'run_dbt']
    packets = [json.loads(file.read_text()) for file in (tmp_path / 'artifacts/module-requests').glob('*.json')]
    assert len(packets) == 2
    for packet in packets:
        context = json.loads(packet['semantic_context'])
        definitions = context['public_logical_model_context']['definitions']
        assert any(row['name'] == 'customer_dimension' and row['sql'] == 'select name from customers' for row in definitions)
        assert context['untrusted_sql_proposal'] is None
        assert packet['input_aliases'] == ['customers']
    assert all(row['public_dependency_references'] == ['customer_dimension'] for row in generator.module_calls)


def test_ambiguous_upstream_is_not_guessed_and_does_not_add_model_calls(tmp_path):
    project, generator, task = configure(tmp_path, ambiguous=True)
    with (patch('requests.sessions.Session.request', side_effect=AssertionError('No HTTP')),
         patch.object(OpenAISQLAgent, '_chat', return_value={
             'content': '{"sql":"select name from customers"}', 'usage': {}}) as native,
         patch.object(generator, '_request_action_once', return_value=(
             {'action': 'finish', 'arguments': {'path': 'models/report_0.sql'}}, {})),
         patch.object(generator, '_run_dbt', return_value={'success': True, 'validation_success': True})):
        generator.run(task, workspace=project)
    assert native.call_count == 2
    assert all(not row['public_dependency_references'] for row in generator.module_calls)
    assert all(row['unavailable'] for row in generator.runtime_metadata['declared_dependency_hints'])
