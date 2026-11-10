"""Targeted post-execution checks stay bounded and preserve unrelated semantics."""

import asyncio
import json
from unittest.mock import AsyncMock, patch

import pytest
import requests
import pandas as pd

from tableflow.extraction.agents.hybrid_sql_agent import HybridSQLAgent
from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent
from tableflow.extraction.config import ExtractionConfig
from tableflow.extraction.core.semantic_guard import diagnose_semantic_guard, review_scope_violations


SCHEMA = {'tables': [{'name': 'events', 'columns': [
    {'name': 'id', 'dtype': 'int64', 'sample_values': ['1', '2']},
    {'name': 'col_1', 'dtype': 'str', 'sample_values': ['aa', 'bb']} ]},
    {'name': 'people', 'columns': [{'name': 'name', 'dtype': 'str', 'sample_values': ['Ada', 'Bo']}]}]}


def kinds(question, sql, count=2, schema=SCHEMA):
    return {row['kind'] for row in diagnose_semantic_guard(question, schema, sql, count)}


def test_competing_named_property_is_a_review_not_automatic_source_selection():
    findings = diagnose_semantic_guard('Return names of people at events.', SCHEMA,
                                      'SELECT col_1 AS name FROM events', 2)
    assert findings[0]['kind'] == 'competing_output_binding'
    assert findings[0]['alternatives'][0]['table'] == 'people'
    assert not kinds('Return values.', 'SELECT col_1 AS value FROM events')


@pytest.mark.parametrize('question,expected', [
    ('Find the youngest participant.', True),
    ('Find the label of the person who owns the cheapest item.', True),
    ('List all youngest participants.', False),
    ('Find the youngest participants.', False),
    ('List the youngest participant per team.', False),
    ('Find people not the youngest participant.', False),
    ('Find people with tag "the youngest participant".', False),
])
def test_singular_grain_does_not_flatten_plural_grouped_or_literal_requests(question, expected):
    sql = 'SELECT col_1 AS label FROM events WHERE id=(SELECT MIN(id) FROM events)'
    assert ('singular_extremum_multiple_rows' in kinds(question, sql)) is expected
    assert 'singular_extremum_multiple_rows' not in kinds(question, sql + ' LIMIT 1')


def test_multiplicity_diagnostic_is_advisory_and_never_changes_count_distinct():
    assert 'unrequested_duplicate_removal' in kinds('Show event labels.', 'SELECT DISTINCT col_1 FROM events')
    assert not kinds('Show distinct event labels.', 'SELECT DISTINCT col_1 FROM events')
    assert not kinds('Count labels.', 'SELECT COUNT(DISTINCT col_1) FROM events', 1)


def test_a_large_limit_is_not_a_single_entity_contract():
    assert 'singular_extremum_multiple_rows' in kinds(
        'Find the cheapest item.', 'SELECT col_1 FROM events LIMIT 100')


def test_keyword_proxy_uses_only_question_named_entity_relation():
    schema = {'tables': [{'name': 'places', 'columns': []}, {'name': 'public_clubs', 'columns': []}]}
    assert 'membership_keyword_proxy' in kinds('List places related to public clubs.',
        "SELECT name FROM places WHERE name LIKE '%club%'", schema=schema)
    assert not kinds('List places with club in the name.',
        "SELECT name FROM places WHERE name LIKE '%club%'", schema=schema)


def test_field_review_cannot_drop_filters_add_distinct_limits_or_null():
    original = 'SELECT col_1 AS name FROM events WHERE id>1'
    findings = [{'kind': 'competing_output_binding'}]
    assert review_scope_violations(original, original.replace('id>1', 'id>0'), findings)
    assert review_scope_violations(original, original.replace('SELECT ', 'SELECT DISTINCT '), findings)
    assert review_scope_violations(original, original + ' LIMIT 1', findings)
    assert 'fabricated_null_projection' in review_scope_violations(
        original, original.replace('col_1 AS name', 'NULL AS name'), findings)
    assert not review_scope_violations(original, original.replace('col_1', 'other'), findings)
    assert review_scope_violations(original, original.replace('col_1', 'other') + ' LIMIT 1',
                                   [{'kind': 'singular_extremum_multiple_rows'}])


def test_alias_competition_without_role_proof_makes_no_extra_call(source):
    specs = [*source, {**source[0], 'name': 'others'}]
    initial = result('SELECT id AS label FROM items')
    agent = OpenAISQLAgent(ExtractionConfig(fast_precision_review=True))
    with patch.object(agent, '_chat', side_effect=AssertionError('Alias ambiguity is not actionable')):
        assert agent.finalize_semantic_guard(initial, question='List item labels.', datasource_specs=specs,
                                             required_columns=['label']) is initial


def test_consumed_identifier_is_a_stronger_projection_conflict_than_alias_competition(tmp_path):
    people = pd.DataFrame({'k0': ['E001', 'E002', 'E003'], 'field_4': ['Skilled'] * 3})
    assignments = pd.DataFrame({'person_id': [1, 2, 3]})
    specs = []
    for name, frame in [('people', people), ('assignments', assignments)]:
        path = tmp_path / (name + '.csv')
        frame.to_csv(path, index=False)
        specs.append({'name': name, 'type': 'csv', 'connection_config': {'file_path': str(path), 'table_name': name}})
    schema = {'tables': [{'name': name, 'rows': len(frame), 'columns': [{'name': col} for col in frame.columns]}
                        for name, frame in [('people', people), ('assignments', assignments)]]}
    sql = "SELECT p.k0 AS other_details FROM people p JOIN assignments a ON CAST(substr(p.k0,2) AS INT)=a.person_id"
    frames = {'people': people, 'assignments': assignments}
    assert 'identifier_as_descriptive_property' in {row['kind'] for row in diagnose_semantic_guard(
        'List person details.', schema, sql, 3, frames)}
    assert 'identifier_as_descriptive_property' not in {row['kind'] for row in diagnose_semantic_guard(
        'List person codes.', schema, sql.replace('other_details', 'code'), 3, frames)}
    original = {'success': True, 'last_sql': sql, 'query_result_data': {
        'data': [{'other_details': value} for value in people.k0], 'columns': ['other_details'], 'row_count': 3},
        'llm_input_tokens': 20, 'llm_output_tokens': 5, 'sdk_num_turns': 1}
    response = {'content': json.dumps({'decision': 'revise', 'issue': 'An identifier is not the descriptive attribute.',
                                       'sql': sql.replace('p.k0 AS other_details', 'p.field_4 AS other_details')}),
                'usage': {'input_tokens': 11, 'output_tokens': 7}}
    agent = OpenAISQLAgent(ExtractionConfig(fast_precision_review=True))
    with patch.object(agent, '_chat', return_value=response) as chat:
        updated = agent.finalize_semantic_guard(original, question='List person details.', datasource_specs=specs,
                                               required_columns=['other_details'])
    # Role suspicion alone, without two other selected entity attributes, does
    # not justify another unconstrained model call.
    assert chat.call_count == 0 and updated is original
    schema['tables'][0]['rows'] = 1000
    assert 'identifier_as_descriptive_property' not in {row['kind'] for row in diagnose_semantic_guard(
        'List person details.', schema, sql, 3, frames)}


@pytest.fixture
def source(tmp_path):
    path = tmp_path / 'items.csv'
    path.write_text('id,label,value\n1,A,9\n2,B,9\n', encoding='utf-8')
    return [{'name': 'items', 'type': 'csv', 'connection_config': {'file_path': str(path), 'table_name': 'items'}}]


def result(sql='SELECT label FROM items WHERE value=(SELECT MIN(value) FROM items)'):
    return {'success': True, 'last_sql': sql, 'query_result_data': {
        'data': [{'label': 'A'}, {'label': 'B'}], 'columns': ['label'], 'row_count': 2},
        'llm_input_tokens': 20, 'llm_output_tokens': 5, 'llm_total_tokens': 25,
        'sdk_num_turns': 1, 'cost': .01, 'llm_usage_complete': True}


def test_bounded_review_accounts_for_usage_and_skips_if_already_reviewed(source):
    agent = OpenAISQLAgent(ExtractionConfig(fast_precision_review=True))
    old = result()
    response = {'content': json.dumps({'sql': old['last_sql'] + ' ORDER BY id LIMIT 1',
                 'decision': 'revise', 'issue': 'Singular result requested.'}),
                'usage': {'input_tokens': 11, 'output_tokens': 7, 'total_tokens': 18, 'cost': .002}}
    with patch.object(agent, '_chat', return_value=response) as chat:
        updated = agent.finalize_semantic_guard(old, question='Find the cheapest item.',
            datasource_specs=source, required_columns=['label'])
        again = agent.finalize_semantic_guard(updated, question='Find the cheapest item.',
            datasource_specs=source, required_columns=['label'])
    assert chat.call_count == 1 and again is updated
    assert updated['query_result_data']['data'] == [{'label': 'A'}]
    assert updated['llm_input_tokens'] == 31 and updated['sdk_num_turns'] == 2
    assert updated['cost'] == pytest.approx(.012)
    assert old['query_result_data']['row_count'] == 2


@pytest.mark.parametrize('mode', ['unsafe', 'unresolved', 'timeout'])
def test_failed_review_keeps_original_and_records_cost_or_unknown_usage(source, mode):
    agent = OpenAISQLAgent(ExtractionConfig(fast_precision_review=True))
    old = result()
    proposed = old['last_sql'] + (' LIMIT 1' if mode == 'unsafe' else ' ORDER BY id')
    if mode == 'unsafe':
        proposed = proposed.replace('value=(SELECT MIN(value) FROM items)', 'value>0')
    response = {'content': json.dumps({'decision': 'revise', 'issue': 'Check grain.', 'sql': proposed}),
                'usage': {'input_tokens': 11, 'output_tokens': 7}}
    with patch.object(agent, '_chat', **({'side_effect': requests.ReadTimeout('offline')}
                      if mode == 'timeout' else {'return_value': response})) as chat:
        updated = agent.finalize_semantic_guard(old, question='Find the cheapest item.',
            datasource_specs=source, required_columns=['label'])
    assert chat.call_count == 1 and updated['last_sql'] == old['last_sql']
    assert updated['sdk_num_turns'] == 2
    assert not updated['semantic_review_history'][0]['accepted']
    assert updated['llm_usage_complete'] is (mode != 'timeout')


def test_clear_fast_and_sdk_paths_share_guard_but_make_no_extra_model_call(source):
    for repaired in (False, True):
        agent = HybridSQLAgent(ExtractionConfig(fast_precision_review=True))
        fast = result('SELECT label FROM items')
        if repaired:
            fast['success'] = False
        agent.fast_agent = type('Fast', (), {'run': lambda self, **kw: fast})()
        agent.repair_agent = type('Repair', (), {'run': AsyncMock(return_value=result('SELECT label FROM items'))})()
        with patch.object(OpenAISQLAgent, '_chat', side_effect=AssertionError('No review needed')):
            actual = asyncio.run(agent.run(question='List item labels.', datasource_specs=source, required_columns=['label']))
        assert actual['success'] and actual['last_sql'] == 'SELECT label FROM items'
