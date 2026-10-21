"""Record-copy role repairs use measured keys, never arithmetic ID fitting."""

import json
import asyncio
from unittest.mock import patch

import pandas as pd
import pytest
import sqlglot
from sqlglot import exp

from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent
from tableflow.extraction.agents.hybrid_sql_agent import HybridSQLAgent
from tableflow.extraction.config import ExtractionConfig
from tableflow.extraction.core.native_engine import execute_native_sql
from tableflow.extraction.core.population_contract import diagnose_relationship_roles
from tableflow.extraction.core.role_bridge import role_bridge_candidates
from tableflow.extraction.tools.core_tools import CoreToolContext


@pytest.fixture(autouse=True)
def no_network():
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Unexpected network request')):
        yield


@pytest.fixture
def setup(tmp_path):
    named = pd.DataFrame({'registration_id': [1, 2, 3, 4], 'member_id': [901, 903, 904, 906],
        'reference': ['course-Alpha', 'course-Beta', 'course-Gamma', 'course-Delta'],
        'fee': [15, 21, 13, 19], 'advisor': ['Advisor A', 'Advisor B', 'Advisor C', 'Advisor D'], 'active': [1] * 4})
    observed = pd.DataFrame({'col_1': named.reference, 'k0': ['M001', 'M003', 'M004', 'M006'],
        'field_2': named.fee, 'field_3': named.advisor}).iloc[[2, 0, 3, 1]].reset_index(drop=True)
    members = pd.DataFrame({'id': [1, 2, 3, 4, 5, 6], 'name': ['Ada', 'Bo', 'Cy', 'De', 'El', 'Fay'], 'active': [1] * 6})
    frames, specs = {'registrations': named, 'observed': observed, 'members': members}, []
    for table, frame in frames.items():
        path = tmp_path / (table + '.csv')
        frame.to_csv(path, index=False)
        specs.append({'name': table, 'type': 'csv', 'connection_config': {'table_name': table, 'file_path': str(path)}})
    ctx = CoreToolContext(question='Return the names of members in registrations with fee at least 15.',
                          datasource_specs=specs, required_columns=['name'])
    agent = OpenAISQLAgent(ExtractionConfig(max_turns=1, fast_column_alignment=True, fast_role_bridge=True))
    schema = agent._schema_context(ctx)
    return ctx, agent, schema


@pytest.mark.parametrize('start', [
    'registrations r JOIN members m ON r.registration_id=m.id AND r.active=m.active',
    'members m JOIN registrations r ON m.id=r.registration_id AND r.active=m.active',
])
def test_safe_natural_key_bridge_preserves_all_other_clauses(setup, start):
    ctx, _, schema = setup
    sql = f'SELECT m.name AS name FROM {start} WHERE r.fee>=15 ORDER BY m.name'
    original = {name: frame.copy(deep=True) for name, frame in ctx.profile_samples.items()}
    findings = diagnose_relationship_roles(schema, sql)
    candidates = role_bridge_candidates(schema, ctx.profile_samples, sql, findings)
    assert len(candidates) == 1
    proposed = candidates[0]['sql']
    tree = sqlglot.parse_one(proposed, read='duckdb')
    assert tree.args['where'].sql() == 'WHERE r.fee >= 15'
    assert tree.args['order'].sql() == 'ORDER BY m.name NULLS LAST'
    assert any(pair.sql() == 'r.active = m.active' for pair in tree.find_all(exp.EQ))
    assert not any(tree.find(kind) for kind in (exp.Sub, exp.Add))
    assert candidates[0]['bridge']['support']['aligned_records'] == 4
    result = execute_native_sql(ctx.datasource_specs, proposed)
    assert result.to_dict(orient='records') == [{'name': 'Ada'}, {'name': 'Cy'}, {'name': 'Fay'}]
    for name, frame in original.items():
        pd.testing.assert_frame_equal(frame, ctx.profile_samples[name])


def test_local_role_repair_is_one_model_request_and_is_auditable(setup):
    ctx, agent, _ = setup
    sql = 'SELECT m.name AS name FROM registrations r JOIN members m ON r.registration_id=m.id WHERE r.fee>=15'
    reply = {'content': json.dumps({'sql': sql}), 'usage': {'input_tokens': 11, 'output_tokens': 7}}
    with patch.object(agent, '_chat', return_value=reply) as chat:
        result = agent.run(question=ctx.question, runtime=ctx)
    assert chat.call_count == 1 and result['sdk_num_turns'] == 1
    assert result['query_result_data']['data'] == [{'name': 'Ada'}, {'name': 'Cy'}, {'name': 'Fay'}]
    repair = result['semantic_review_history'][0]
    assert repair['outcome'] == 'local_record_role_repair' and repair['model_calls'] == 0
    assert repair['original_sql'] == sql and repair['proposed_sql'] != sql
    assert result['llm_input_tokens'] == 11 and result['llm_output_tokens'] == 7
    assert len(result['sql_history']) == 2


@pytest.mark.parametrize('failure', ['duplicate_anchor', 'uncorroborated', 'incomplete', 'documentation'])
def test_weak_correspondences_and_explicit_documentation_do_not_trigger_auto_repair(setup, failure):
    ctx, _, schema = setup
    sql = 'SELECT m.name AS name FROM registrations r JOIN members m ON r.registration_id=m.id'
    diagnostics = diagnose_relationship_roles(schema, sql)
    if failure == 'duplicate_anchor':
        ctx.profile_samples['observed']['col_1'] = ['course-Alpha'] * 4
    elif failure == 'uncorroborated':
        ctx.profile_samples['observed']['field_2'] = [87, 21, 10, 32]
    elif failure == 'incomplete':
        next(table for table in schema['tables'] if table['name'] == 'observed')['rows'] = 500
    else:
        schema['semantic_context'] = 'Registration IDs are the documented member identity for this integration.'
    assert not role_bridge_candidates(schema, ctx.profile_samples, sql, diagnostics)


def test_outer_joins_and_undocumented_arithmetic_are_not_rewritten(setup):
    ctx, _, schema = setup
    base = 'SELECT m.name AS name FROM registrations r JOIN members m ON r.registration_id=m.id'
    findings = diagnose_relationship_roles(schema, base)
    for sql in [base.replace(' JOIN ', ' LEFT JOIN '), base.replace('r.registration_id=', 'r.registration_id-100=')]:
        assert not role_bridge_candidates(schema, ctx.profile_samples, sql, findings)


def test_rejected_local_sql_keeps_the_original_successful_result(setup):
    ctx, agent, schema = setup
    sql = 'SELECT name FROM members'
    ctx.execute_sql(sql)
    original = ctx.last_success
    with patch('tableflow.extraction.core.role_bridge.role_bridge_candidates', return_value=[{'sql': 'SELECT missing FROM members'}]):
        assert not agent._repair_record_roles(ctx, schema, [{'kind': 'synthetic'}])
    assert ctx.last_success is original and ctx.last_sql == sql


def test_corroborated_fk_in_the_already_selected_copy_needs_no_new_bridge(setup):
    ctx, agent, _ = setup
    ctx.profile_samples['observed']['registration_id'] = [1, 2, 3, 4]
    observed = next(spec for spec in ctx.datasource_specs if spec['name'] == 'observed')
    ctx.profile_samples['observed'].to_csv(observed['connection_config']['file_path'], index=False)
    # A fresh context sees the added physical column, rather than mutating schema metadata.
    ctx = CoreToolContext(question=ctx.question, datasource_specs=ctx.datasource_specs, required_columns=['name'])
    schema = agent._schema_context(ctx)
    sql = 'SELECT m.name AS name FROM observed o JOIN members m ON o.registration_id=m.id ORDER BY m.name'
    findings = diagnose_relationship_roles(schema, sql)
    candidates = role_bridge_candidates(schema, ctx.profile_samples, sql, findings)
    assert len(candidates) == 1 and candidates[0]['bridge'] is None
    assert 'registration_id' not in candidates[0]['sql']
    actual = execute_native_sql(ctx.datasource_specs, candidates[0]['sql'])
    assert actual.to_dict(orient='records') == [{'name': 'Ada'}, {'name': 'Cy'}, {'name': 'De'}, {'name': 'Fay'}]
    assert len(list(sqlglot.parse_one(candidates[0]['sql']).find_all(exp.Table))) == 2
    # A label alone is insufficient if independent attributes no longer align.
    ctx.profile_samples['observed']['field_2'] = [700, 400, 200, 100]
    assert not role_bridge_candidates(schema, ctx.profile_samples, sql, findings)


@pytest.mark.parametrize('reverse', [False, True])
def test_own_id_is_not_a_repeated_reference_to_a_named_unique_parent(reverse):
    frames = {'projects': pd.DataFrame({'project_id': [1, 2, 3, 4, 5, 6],
                'k2': ['D1', 'D3', 'D1', 'D2', 'D3', 'D2']}),
              'departments': pd.DataFrame({'department_id': [1, 2, 3], 'label': ['A', 'B', 'C']})}
    schema = {'tables': [{'name': name, 'rows': len(frame),
                         'columns': [{'name': column} for column in frame.columns]}
                        for name, frame in frames.items()]}
    sources = ('departments d JOIN projects p ON d.department_id=p.project_id' if reverse else
               'projects p JOIN departments d ON p.project_id=d.department_id')
    sql = 'SELECT p.project_id,d.label FROM ' + sources
    findings = diagnose_relationship_roles(schema, sql)
    proposed = role_bridge_candidates(schema, frames, sql, findings)
    assert len(proposed) == 1 and proposed[0]['join_coverage']['left'] == 1
    assert 'p"."k2' in proposed[0]['sql']
    assert proposed[0]['trigger']['parent_role_support']['basis'] == 'physical_parent_label'
    frames['projects']['k3'] = frames['projects']['k2']
    schema['tables'][0]['columns'].append({'name': 'k3'})
    ambiguous = role_bridge_candidates(schema, frames, sql, diagnose_relationship_roles(schema, sql))
    assert len(ambiguous) == 2  # The caller must not select one of two plausible references.
    schema['tables'][0]['rows'] = 1000
    assert not role_bridge_candidates(schema, frames, sql, findings)


def test_parent_id_label_alone_without_an_entity_or_child_role_is_insufficient():
    schema = {'tables': [{'name': 'events', 'columns': [{'name': 'event_id'}, {'name': 'k0'}]},
                         {'name': 'other', 'columns': [{'name': 'id'}]}]}
    assert not diagnose_relationship_roles(schema,
        'SELECT * FROM events e JOIN other o ON e.event_id=o.id')


def test_a_record_counter_can_be_corrected_to_the_corresponding_column_without_a_new_table():
    frames = {'named': pd.DataFrame({'event_id': [1, 2, 3, 4], 'label': ['a', 'b', 'c', 'd']}),
              'observed': pd.DataFrame({'field_1': [4, 3, 2, 1], 'field_2': [1, 2, 3, 4]})}
    schema = {'tables': [{'name': name, 'rows': len(frame)} for name, frame in frames.items()]}
    schema['tables'][1]['columns'] = [{'name': 'field_2', 'alignment_label_hypothesis': {
        'candidate_label': 'event_id', 'label_source_table': 'named', 'aligned_records': 4}}]
    diagnostics = [{'kind': 'record_aligned_column_role_conflict', 'source_table': 'observed',
                    'related_table': 'named', 'used_column': 'field_1', 'candidate_column': 'field_2',
                    'related_column': 'event_id'}]
    sql = 'SELECT n.label FROM named n JOIN observed o ON n.event_id=o.field_1'
    candidates = role_bridge_candidates(schema, frames, sql, diagnostics)
    assert len(candidates) == 1 and candidates[0]['bridge'] is None
    assert 'field_2' in candidates[0]['sql'] and 'field_1' not in candidates[0]['sql']


def test_explicit_subset_membership_uses_a_semi_join_without_model_repair(setup):
    ctx, agent, _ = setup
    ctx.question = 'Return the names of registrations.'
    sql = 'SELECT m.name AS name FROM members m WHERE m.id>1 ORDER BY m.id'
    reply = {'content': json.dumps({'sql': sql}), 'usage': {'input_tokens': 7, 'output_tokens': 8}}
    with patch.object(agent, '_chat', return_value=reply) as chat:
        result = agent.run(question=ctx.question, runtime=ctx)
    assert chat.call_count == 1 and 'SEMI JOIN' in result['last_sql']
    assert result['query_result_data']['data'] == [{'name': 'Cy'}, {'name': 'De'}, {'name': 'Fay'}]
    assert result['semantic_review_history'][0]['kind'] == 'verified_membership_filter'


def test_clear_all_entity_request_does_not_add_an_unrequested_subset_filter(setup):
    ctx, agent, _ = setup
    ctx.question = 'Return all member names.'
    reply = {'content': json.dumps({'sql': 'SELECT name FROM members'}), 'usage': {'input_tokens': 7, 'output_tokens': 8}}
    with patch.object(agent, '_chat', return_value=reply) as chat:
        result = agent.run(question=ctx.question, runtime=ctx)
    assert chat.call_count == 1 and len(result['query_result_data']['data']) == 6
    assert not result['semantic_review_history']


def test_output_label_index_exposes_physical_alternatives_without_selecting_a_source(setup):
    ctx, agent, _ = setup
    ctx.required_columns = ['member_id']
    schema = agent._schema_context(ctx)
    row = schema['output_label_candidates'][0]
    assert row['output_alias'] == 'member_id'
    assert {(item['table'], item['column']) for item in row['candidates']} == {
        ('registrations', 'member_id'), ('observed', 'k0')}
    assert any(item['label_basis'] == 'record_alignment' for item in row['candidates'])
    assert all('preferred' not in item and 'confidence' not in item for item in row['candidates'])


def test_sdk_repair_result_is_checked_by_the_same_local_role_guard(setup):
    ctx, _, _ = setup
    bad = 'SELECT m.name AS name FROM registrations r JOIN members m ON r.registration_id=m.id WHERE r.fee>=15'
    bad_frame = execute_native_sql(ctx.datasource_specs, bad)
    class Repair:
        calls = 0
        async def run(self, **kwargs):
            self.calls += 1
            return {'success': True, 'last_sql': bad, 'query_result_data': {
                'data': bad_frame.to_dict(orient='records'), 'columns': ['name'], 'row_count': len(bad_frame)},
                'llm_input_tokens': 13, 'llm_output_tokens': 17, 'llm_total_tokens': 30,
                'sdk_num_turns': 1, 'repair_selected_source': 'synthetic_sdk'}
    repair = Repair()
    hybrid = HybridSQLAgent(ExtractionConfig(max_turns=1, fast_column_alignment=True, fast_role_bridge=True),
                            repair_agent=repair)
    reply = {'content': json.dumps({'sql': 'SELECT name FROM members WHERE id<0'}),
             'usage': {'input_tokens': 11, 'output_tokens': 7}}
    with patch.object(OpenAISQLAgent, '_chat', return_value=reply) as chat:
        result = asyncio.run(hybrid.run(question=ctx.question, datasource_specs=ctx.datasource_specs,
                                       required_columns=['name']))
    assert chat.call_count == 1 and repair.calls == 1
    assert result['query_result_data']['data'] == [{'name': 'Ada'}, {'name': 'Cy'}, {'name': 'Fay'}]
    assert result['semantic_review_history'][-1]['phase'] == 'post_sdk'
    assert result['semantic_review_history'][-1]['model_calls'] == 0
    assert result['hybrid_metrics']['selected_phase'] == 'repair'
    assert result['llm_input_tokens'] == 24 and result['llm_output_tokens'] == 24
