"""Two-stage planning stays bounded and cannot invent physical columns."""

import json
from unittest.mock import patch

import pytest

from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent
from tableflow.extraction.config import ExtractionConfig


def reply(payload):
    return {'content': json.dumps(payload), 'usage': {'input_tokens': 10, 'output_tokens': 2, 'total_tokens': 12}}


@pytest.fixture
def source(tmp_path):
    path = tmp_path / 'data.csv'
    path.write_text('col_1,col_2\n1,20\n2,40\n', encoding='utf-8')
    return {'name': 'data', 'type': 'csv', 'connection_config': {'file_path': str(path), 'table_name': 'data'}}


def test_planning_precedes_sql_and_accounts_for_both_requests(source):
    plan = {'sources': ['data'], 'outputs': [{'alias': 'value', 'table': 'data', 'column': 'col_2'}]}
    agent = OpenAISQLAgent(ExtractionConfig(max_turns=1, fast_semantic_planning=True))
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline')), \
            patch.object(agent, '_chat', side_effect=[reply(plan), reply({'sql': 'SELECT col_2 AS value FROM data'})]) as chat:
        result = agent.run(question='List recorded values.', datasource_specs=[source], required_columns=['value'])
    assert result['query_result_data']['data'] == [{'value': 20}, {'value': 40}]
    assert result['semantic_plan'] == plan and result['sdk_num_turns'] == 2
    assert result['llm_input_tokens'] == 20 and chat.call_args_list[0].kwargs == {'max_tokens': 1400}
    packet = json.loads(chat.call_args_list[0].args[0][1]['content'])
    assert packet['aligned_rows'][0]['row_values_in_schema_column_order'] == [['1', '20'], ['2', '40']]
    assert 'current_sql' not in packet
    assert 'semantic_hypothesis' in chat.call_args_list[1].args[0][1]['content']


@pytest.mark.parametrize('plan', [
    {}, {'sources': ['invented'], 'outputs': [{'alias': 'value', 'table': 'data', 'column': 'col_2'}]},
    {'sources': ['data'], 'outputs': [{'alias': 'value', 'table': [], 'column': 'col_2'}]},
    {'sources': ['data'], 'outputs': [{'alias': 'value', 'table': 'data', 'column': ['col_2']}]},
    {'sources': ['data'], 'outputs': [{'alias': 'value', 'table': 'data', 'column': 'missing'}]},
])
def test_invalid_plan_falls_back_without_an_additional_planning_retry(source, plan):
    agent = OpenAISQLAgent(ExtractionConfig(max_turns=1, fast_semantic_planning=True))
    with patch.object(agent, '_chat', side_effect=[reply(plan), reply({'sql': 'SELECT col_2 AS value FROM data'})]) as chat:
        result = agent.run(question='List recorded values.', datasource_specs=[source], required_columns=['value'])
    assert result['success'] and not result['semantic_plan'] and chat.call_count == 2


def test_clear_schema_skips_planner_and_conflicting_modes_are_rejected(tmp_path):
    path = tmp_path / 'data.csv'
    path.write_text('name\nAda\n', encoding='utf-8')
    spec = {'name': 'data', 'type': 'csv', 'connection_config': {'file_path': str(path), 'table_name': 'data'}}
    agent = OpenAISQLAgent(ExtractionConfig(max_turns=1, fast_semantic_planning=True))
    with patch.object(agent, '_chat', return_value=reply({'sql': 'SELECT name FROM data'})) as chat:
        assert agent.run(question='List names.', datasource_specs=[spec], required_columns=['name'])['success']
    assert chat.call_count == 1
    from tableflow.extraction import ExtractionEntry
    with pytest.raises(ValueError, match='not both'):
        ExtractionEntry(fast_semantic_planning=True, fast_semantic_review=True)


def test_evidence_checks_share_the_generation_request_and_do_not_mutate_base_schema(source):
    from tableflow.extraction.tools.core_tools import CoreToolContext
    ctx = CoreToolContext(question='List recorded values.', datasource_specs=[source], required_columns=['value'])
    original = json.dumps(ctx.schema_payload(), sort_keys=True)
    check = {'population': 'all rows', 'measure_binding': 'data.col_2 is the selected value',
             'relationship_roles': 'single table', 'answer_grain': 'one row per input record'}
    agent = OpenAISQLAgent(ExtractionConfig(max_turns=1, fast_evidence_checks=True))
    with patch.object(agent, '_chat', return_value=reply({
            'sql': 'SELECT col_2 AS value FROM data', 'evidence_check': check})) as chat:
        result = agent.run(question=ctx.question, runtime=ctx)
    assert chat.call_count == 1 and not chat.call_args.kwargs
    assert result['evidence_check'] == check and result['sdk_num_turns'] == 1
    assert result['llm_input_tokens'] == 10
    assert 'within 80 words' in chat.call_args.args[0][0]['content']
    assert '"numeric_range": ["20", "40"]' in chat.call_args.args[0][1]['content']
    assert json.dumps(ctx.schema_payload(), sort_keys=True) == original


def test_evidence_checks_do_not_expand_a_clear_non_ranking_query(tmp_path):
    path = tmp_path / 'data.csv'
    path.write_text('name\nAda\n', encoding='utf-8')
    spec = {'name': 'data', 'type': 'csv', 'connection_config': {'file_path': str(path), 'table_name': 'data'}}
    messages = []
    for enabled in (False, True):
        agent = OpenAISQLAgent(ExtractionConfig(max_turns=1, fast_evidence_checks=enabled))
        with patch.object(agent, '_chat', return_value=reply({'sql': 'SELECT name FROM data'})) as chat:
            assert agent.run(question='List names.', datasource_specs=[spec], required_columns=['name'])['success']
        assert chat.call_count == 1
        messages.append(chat.call_args.args[0])
    assert messages[0] == messages[1]


def test_superlative_triggers_checks_without_anonymous_columns(tmp_path):
    from tableflow.extraction.tools.core_tools import CoreToolContext
    path = tmp_path / 'participants.csv'
    path.write_text('name,age\nAda,30\nBo,25\n', encoding='utf-8')
    spec = {'name': 'participants', 'type': 'csv', 'connection_config': {
        'file_path': str(path), 'table_name': 'participants'}}
    agent = OpenAISQLAgent(ExtractionConfig(fast_evidence_checks=True))
    ctx = CoreToolContext(question='Who is the youngest participant?', datasource_specs=[spec], required_columns=['name'])
    assert agent._needs_evidence_checks(ctx)


def test_planner_receives_grounded_relationships_and_the_explicit_model_budget(source):
    from tableflow.extraction.tools.core_tools import CoreToolContext
    ctx = CoreToolContext(question='List recorded values.', datasource_specs=[source], required_columns=['value'])
    agent = OpenAISQLAgent(ExtractionConfig(fast_semantic_planning=True, fast_max_output_tokens=2400))
    observations = [{'left': 'observed', 'left_column': 'k0', 'right': 'members', 'right_column': 'id',
                     'coverage': {'left': 1, 'right': .5, 'left_unique': False, 'right_unique': True},
                     'normalization_sql': {'left': 'observed.k0', 'right': 'members.id'}}]
    with patch.object(agent, '_chat', return_value=reply({})) as chat:
        agent._plan_semantics(ctx, agent._schema_context(ctx), {'relationship_observations': observations})
    packet = json.loads(chat.call_args.args[0][1]['content'])
    assert packet['relationship_observations'] == observations
    assert chat.call_count == 1 and chat.call_args.kwargs == {'max_tokens': 2400}
