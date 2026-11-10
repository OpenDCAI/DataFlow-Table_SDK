"""A bounded field choice cannot rewrite SQL or fabricate answer values."""

import json
from unittest.mock import patch

import pandas as pd
import pytest
import requests
import sqlglot

from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent
from tableflow.extraction.config import ExtractionConfig
from tableflow.extraction.core.property_binding import property_binding_candidate


SQL = 'SELECT p.first_name, p.last_name, p.field_3 AS other_details FROM people p JOIN links l ON p.k0=l.person_id'


@pytest.fixture
def source(tmp_path):
    frames = {'people': pd.DataFrame({'k0': [1, 2, 3], 'first_name': ['Ada', 'Bo', 'Cy'],
        'last_name': ['Alpha', 'Beta', 'Gamma'], 'field_3': [17, 2, 10], 'field_4': ['Experienced'] * 3}),
        'links': pd.DataFrame({'person_id': [1, 2, 3]})}
    specs = []
    for name, frame in frames.items():
        path = tmp_path / (name + '.csv')
        frame.to_csv(path, index=False)
        specs.append({'name': name, 'type': 'csv', 'connection_config': {'file_path': str(path), 'table_name': name}})
    schema = {'tables': [{'name': name, 'rows': len(frame)} for name, frame in frames.items()]}
    return frames, specs, schema


def test_candidate_changes_one_projection_and_nothing_else(source):
    frames, _, schema = source
    candidate = property_binding_candidate(SQL + ' WHERE p.k0>1 ORDER BY p.k0', schema, frames)
    before, after = sqlglot.parse_one(SQL + ' WHERE p.k0>1 ORDER BY p.k0'), sqlglot.parse_one(candidate['sql'])
    for key in ('from_', 'joins', 'where', 'order'):
        assert before.args[key] == after.args[key]
    assert candidate['candidate_column'] == 'field_4'
    assert candidate['other_selected_properties'] == ['first_name', 'last_name']
    assert candidate['unchanged_outputs'] == ['first_name', 'last_name']
    assert 'NULL' not in candidate['sql'] and 'field_4' in after.expressions[-1].sql()


def test_optional_description_may_be_sparse_but_cannot_be_invented_from_all_nulls(source):
    frames, _, schema = source
    frames['people']['field_4'] = ['Experienced', None, None]
    candidate = property_binding_candidate(SQL, schema, frames)
    assert candidate['candidate_non_null_rows'] == 1 and candidate['entity_rows'] == 3
    assert candidate['candidate_values'] == ['Experienced']
    frames['people']['field_4'] = [None] * 3
    assert not property_binding_candidate(SQL, schema, frames)


@pytest.mark.parametrize('mode', ['ambiguous', 'incomplete', 'documentation', 'no_context', 'named_property'])
def test_insufficient_or_explicit_property_semantics_are_not_overridden(source, mode):
    frames, _, schema = source
    sql = SQL
    if mode == 'ambiguous':
        frames['people']['field_5'] = ['other'] * 3
    elif mode == 'incomplete':
        schema['tables'][0]['rows'] = 1000
    elif mode == 'documentation':
        schema['semantic_context'] = 'The numeric detail is a documented priority score.'
    elif mode == 'no_context':
        sql = SQL.replace('p.first_name, p.last_name, ', '')
    else:
        frames['people'] = frames['people'].rename(columns={'field_3': 'other_details'})
        sql = SQL.replace('p.field_3 AS other_details', 'p.other_details')
    assert not property_binding_candidate(sql, schema, frames)


@pytest.mark.parametrize('choice', [True, False, 'true', 'malformed', 'timeout'])
def test_one_short_choice_cannot_supply_its_own_sql_or_values(source, choice):
    _, specs, _ = source
    original = {'success': True, 'last_sql': SQL, 'query_result_data': {'columns': ['first_name', 'last_name', 'other_details'],
        'row_count': 3, 'data': [{'first_name': 'Ada', 'last_name': 'Alpha', 'other_details': 17},
                              {'first_name': 'Bo', 'last_name': 'Beta', 'other_details': 2},
                              {'first_name': 'Cy', 'last_name': 'Gamma', 'other_details': 10}]},
        'llm_input_tokens': 10, 'llm_output_tokens': 5, 'sdk_num_turns': 1,
        'generation_plan': {'selected_tables': ['people', 'links'], 'join_keys': ['p.k0=l.person_id'],
                            'column_bindings': {'first_name': 'people.first_name'}}}
    def response(messages, **kwargs):
        packet = json.loads(messages[1]['content'])
        target = next(key for key, value in packet['choices'].items() if value['values'] == ['Experienced'])
        selected = target if choice is True else ('b' if target == 'a' else 'a') if choice is False else choice
        return {'content': 'not JSON' if choice == 'malformed' else json.dumps({
            'choice': selected, 'issue': 'Descriptive text better matches details.',
            'sql': 'SELECT NULL AS other_details'}), 'usage': {'input_tokens': 11, 'output_tokens': 7}}
    agent = OpenAISQLAgent(ExtractionConfig(fast_precision_review=True))
    with patch.object(agent, '_chat', side_effect=requests.ReadTimeout('offline') if choice == 'timeout' else response) as chat:
        updated = agent.finalize_semantic_guard(original, question='List names and other details.',
            datasource_specs=specs, required_columns=['first_name', 'last_name', 'other_details'])
    assert chat.call_count == 1 and chat.call_args.kwargs['max_tokens'] == 300
    assert updated['sdk_num_turns'] == 2
    if choice is True:
        assert updated['semantic_review_history'][0]['accepted']
        assert {row['other_details'] for row in updated['query_result_data']['data']} == {'Experienced'}
        assert updated['generation_plan']['selected_tables'] == original['generation_plan']['selected_tables']
        assert updated['generation_plan']['column_bindings']['first_name'] == 'people.first_name'
        assert 'NULL' not in updated['last_sql']
    else:
        assert not updated['semantic_review_history'][0]['accepted']
        assert updated['last_sql'] == original['last_sql']
    assert updated['llm_usage_complete'] is (choice != 'timeout')


def test_opt_in_text_policy_preserves_real_nulls_other_outputs_and_model_usage(source):
    frames, specs, _ = source
    frames['people']['field_4'] = ['Experienced', None, None]
    frames['people'].to_csv(specs[0]['connection_config']['file_path'], index=False)
    rows = [{'first_name': first, 'last_name': last, 'other_details': number}
            for first, last, number in zip(frames['people'].first_name, frames['people'].last_name, frames['people'].field_3)]
    initial = {'success': True, 'last_sql': SQL, 'query_result_data': {'data': rows,
        'columns': ['first_name', 'last_name', 'other_details'], 'row_count': 3},
        'llm_input_tokens': 10, 'llm_output_tokens': 4, 'sdk_num_turns': 1, 'cost': .002}
    required = ['first_name', 'last_name', 'other_details']
    default = OpenAISQLAgent(ExtractionConfig())
    assert default.finalize_descriptive_binding(initial, question='List names and other details.',
        datasource_specs=specs, required_columns=required) is initial
    agent = OpenAISQLAgent(ExtractionConfig(fast_descriptive_binding=True))
    with patch.object(agent, '_chat', side_effect=AssertionError('Local policy cannot call a model')):
        actual = agent.finalize_descriptive_binding(initial, question='List names and other details.',
            datasource_specs=specs, required_columns=required)
    observed = [row['other_details'] for row in actual['query_result_data']['data']]
    assert observed[0] == 'Experienced' and all(pd.isna(value) for value in observed[1:])
    assert actual['llm_input_tokens'] == 10 and actual['sdk_num_turns'] == 1 and actual['cost'] == .002
    assert actual['semantic_review_history'][0]['semantic_certainty'] == 'heuristic_not_a_field_declaration'
    assert all(before['first_name'] == after['first_name'] and before['last_name'] == after['last_name']
               for before, after in zip(rows, actual['query_result_data']['data']))
