"""Generic, offline regressions for bounded planning and result evidence."""

import json
from unittest.mock import Mock, patch

import pandas as pd
import pytest
import duckdb

from tableflow.extraction.core.evidence_quality import (
    join_sample_evidence, join_structure_bonus, named_query_dependencies, sample_key_profile,
    normalized_key_expression,
    join_name_prior,
)


def test_edge_budget_preserves_distinct_cardinality_hypotheses():
    from tableflow.extraction.core.grounded_evidence import relationship_observations
    def edge(column, right_unique, left_coverage, right_coverage):
        return {'left': 'memberships', 'left_column': 'person_id', 'right': 'people',
                'right_column': column, 'coverage': {'left_unique': True, 'right_unique': right_unique,
                'left': left_coverage, 'right': right_coverage, 'complete': True}}
    candidates = [edge('household_size', False, .5, 1), edge('rating', False, .5, .8),
                  edge('id', True, 1, .45)]
    selected = relationship_observations(candidates, limit=2)
    assert len(selected) == 2
    assert {row['right_column'] for row in selected} == {'household_size', 'id'}


def test_diversity_does_not_hide_a_second_candidate_when_no_other_structure_exists():
    from tableflow.extraction.core.grounded_evidence import relationship_observations
    candidates = [{'left': 'x', 'left_column': name, 'right': 'y', 'right_column': 'id',
                   'coverage': {'left_unique': True, 'right_unique': True, 'left': 1, 'right': 1}}
                  for name in ['own_id', 'parent_id']]
    assert len(relationship_observations(candidates, limit=2)) == 2
from tableflow.extraction.core.result_checks import inspect_null_origins
from tableflow.extraction.tools import core_tools
from tableflow.extraction.tools.core_tools import CoreToolContext, _cross_datasource_join_candidates, datasource_set_plan


@pytest.fixture(autouse=True)
def offline_only():
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Network forbidden')):
        yield


def source(tmp_path, name, text):
    path = tmp_path / f'{name}.csv'
    path.write_text(text, encoding='utf-8')
    return {'name': name, 'type': 'csv', 'connection_config': {'file_path': str(path), 'table_name': name}}


def unpack(result):
    return json.loads(result['content'][0]['text'])


def test_foreign_key_row_coverage_beats_larger_distinct_pk_overlap():
    frames = {0: ('customers', pd.DataFrame({'k0': range(1, 7)})),
              1: ('orders', pd.DataFrame({'order_id': range(1, 16),
                                         'customer_id': [1, 1, 2, 2, 2, 3, 3, 3, 4, 4, 4, 5, 5, 5, 5]}))}
    with patch.object(core_tools, 'sample_key_profile', wraps=sample_key_profile) as profiler:
        candidates = _cross_datasource_join_candidates(frames, sample_values=2)[0]
    assert profiler.call_count == 3
    assert candidates[0]['right_column'] == 'customer_id'
    assert candidates[0]['coverage']['right'] == 1.0
    wrong = next(row for row in candidates if row['right_column'] == 'order_id')
    assert wrong['coverage']['right'] == 0.4
    assert wrong['confidence'] < candidates[0]['confidence']


def test_truncated_samples_do_not_claim_complete_relation_evidence():
    left = sample_key_profile(pd.Series(range(100)), 10)
    right = sample_key_profile(pd.Series(range(100)), 10)
    evidence = join_sample_evidence(left, right, key_like=True)
    assert not evidence['coverage']['complete']
    full = {**evidence['coverage'], 'complete': True}
    assert join_structure_bonus(evidence['coverage']) < join_structure_bonus(full)


def test_identical_column_distributions_share_work_without_aliasing_results():
    frames = {0: ('parent', pd.DataFrame({'id': [1, 2, 3], 'copy_key': [1, 2, 3]})),
              1: ('child', pd.DataFrame({'parent_id': [1, 1, 2], 'parent_key': [1, 1, 2]}))}
    with patch.object(core_tools, 'join_sample_evidence', wraps=join_sample_evidence) as compute:
        candidates = _cross_datasource_join_candidates(frames, sample_values=2, candidate_limit=None)
    assert compute.call_count == 1
    assert len(candidates[0]) == 4
    candidates[0][0]['coverage']['left'] = -1
    assert candidates[0][1]['coverage']['left'] >= 0


def test_unrelated_columns_are_pruned_before_pair_statistics():
    frames = {0: ('left', pd.DataFrame({'color': ['red', 'blue']})),
              1: ('right', pd.DataFrame({'shape': ['circle', 'square']}))}
    with patch.object(core_tools, 'join_sample_evidence', side_effect=AssertionError('Unnecessary comparison')):
        assert _cross_datasource_join_candidates(frames, sample_values=2) == {0: [], 1: []}


def test_normalization_collision_is_not_a_verified_join():
    left = sample_key_profile(pd.Series(['US001', 'UK001']), 10)
    right = sample_key_profile(pd.Series(['001', '002']), 10)
    result = join_sample_evidence(left, right, key_like=True)
    assert result['normalization_ambiguous']
    assert result['coverage']['comparison'] == 'raw'


def test_padded_ids_are_only_normalization_candidates():
    left = sample_key_profile(pd.Series(['C001', 'C002']), 10)
    right = sample_key_profile(pd.Series(['0001', '0002']), 10)
    result = join_sample_evidence(left, right, key_like=True)
    assert not result['normalization_ambiguous']
    assert result['coverage']['comparison'] == 'normalized_candidate'


def test_large_integer_keys_do_not_collapse_through_float_conversion():
    profile = sample_key_profile(pd.Series([2**60, 2**60 + 1], dtype='uint64'), 10)
    assert len(profile['raw']) == 2
    assert len(profile['normalized']) == 2


def test_format_expression_executes_on_prefixes_padding_integral_floats_and_nulls():
    left = pd.DataFrame({'entity_key': ['ENTITY-0001', 'ENTITY-0002', 'bad', None]})
    right = pd.DataFrame({'entity_key': [1.0, 2.0, 3.0]})
    lsql = normalized_key_expression('left_data', 'entity_key', sample_key_profile(left.entity_key, 20))
    rsql = normalized_key_expression('right_data', 'entity_key', sample_key_profile(right.entity_key, 20))
    with duckdb.connect() as conn:
        conn.register('left_data', left)
        conn.register('right_data', right)
        assert conn.execute(f'SELECT count(*) FROM left_data JOIN right_data ON {lsql}={rsql}').fetchone() == (2,)


def test_format_expression_preserves_large_integer_identity_and_rejects_ambiguity():
    values = pd.Series(['C' + str(2**60), 'C' + str(2**60 + 1)])
    expr = normalized_key_expression('data', 'key', sample_key_profile(values, 20))
    with duckdb.connect() as conn:
        conn.register('data', pd.DataFrame({'key': values}))
        result = conn.execute(f'SELECT {expr} FROM data').fetchall()
    assert result[0] != result[1]
    for source in [['US001', 'UK001'], ['0001', '1'], ['C' + '9' * 39]]:
        assert normalized_key_expression('data', 'key', sample_key_profile(pd.Series(source), 20)) is None
    assert normalized_key_expression('data', 'key', sample_key_profile(pd.Series(['C001']), 20), dialect='postgres') is None


def test_format_expression_rejects_fractional_and_malformed_keys_without_backslash_escaping():
    expr = normalized_key_expression('data', 'key', sample_key_profile(pd.Series(['C001', 'C002']), 20))
    assert '\\' not in expr
    with duckdb.connect() as conn:
        conn.register('data', pd.DataFrame({'key': ['C001.0', '2.00', '2.5', 'bad', 'X1Y2', None]}))
        values = conn.execute(f'SELECT {expr} FROM data').fetchall()
    assert values[:2] == [(1,), (2,)]
    assert values[2:] == [(None,)] * 4


def test_grounded_relationships_drop_unsupported_edges_and_preserve_pair_diversity():
    from tableflow.extraction.core.grounded_evidence import relationship_observations
    def edge(left, right, column, unique, fanout, matched=1):
        return {'left': left, 'left_column': column, 'right': right, 'right_column': column,
                'confidence': .99, 'coverage': {'left': matched, 'right': matched,
                    'left_unique': unique, 'right_unique': unique, 'complete': True,
                    'left_fanout': fanout, 'right_fanout': fanout}}
    inputs = [edge('a', 'b', 'label', False, 20), edge('a', 'b', 'id', True, 1),
              edge('a', 'b', 'key2', True, 1), edge('a', 'b', 'key3', True, 1),
              edge('b', 'c', 'id', True, 1), edge('x', 'y', 'id', True, 1, matched=0)]
    rows = relationship_observations(inputs + inputs, limit=3)
    assert len(rows) == 3
    assert all('confidence' not in row for row in rows)
    assert sum(row['right'] == 'b' for row in rows) == 2
    assert rows[-1]['right'] == 'c'
    assert relationship_observations(inputs, limit=0) == []


def test_supported_format_bridge_survives_stronger_unrelated_candidate_truncation():
    from tableflow.extraction.core.grounded_evidence import relationship_observations, has_supported_format_bridge
    decoys = [{'left': f'copy{i}', 'left_column': 'id', 'right': f'snapshot{i}', 'right_column': 'id',
               'coverage': {'left': 1, 'right': 1, 'left_unique': True, 'right_unique': True,
                            'left_complete': True, 'right_complete': True, 'complete': True}}
              for i in range(10)]
    bridge = {'left': 'entities', 'left_column': 'key', 'right': 'members', 'right_column': 'key',
              'normalization_sql': {'left': 'normalize_l', 'right': 'normalize_r'},
              'coverage': {'left': .4, 'right': 1, 'left_unique': True, 'right_unique': True,
                           'left_complete': True, 'right_complete': True, 'complete': True}}
    assert not has_supported_format_bridge(relationship_observations([*decoys, bridge]))
    selected = relationship_observations([*decoys, bridge], preserve_format_bridges=True)
    assert len(selected) == 8 and has_supported_format_bridge(selected)
    assert len({(r['left'], r['left_column'], r['right'], r['right_column']) for r in selected}) == 8


def test_format_router_eligibility_does_not_depend_on_the_display_packet(tmp_path):
    from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent
    from tableflow.extraction.config import ExtractionConfig
    specs = [source(tmp_path, 'entities', 'k0,label\nE001,A\nE002,B\n'),
             source(tmp_path, 'members', 'k1,amount\n001,5\n002,8\n')]
    ctx = CoreToolContext(question='List member labels.', datasource_specs=specs, required_columns=['label'])
    agent = OpenAISQLAgent(ExtractionConfig(fast_context_mode='format_adaptive'))
    with patch('tableflow.extraction.core.grounded_evidence.relationship_observations', return_value=[]):
        assert agent._use_grounded_evidence(ctx)
        assert ctx.grounded_evidence_cache['relationship_observations'] == []
    assert ctx.grounded_format_bridge_supported


def test_grounded_mode_uses_cached_data_and_no_flat_join_or_semantic_recommendations(tmp_path):
    from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent
    from tableflow.extraction.config import ExtractionConfig
    specs = [source(tmp_path, 'users', 'k0,col_1\nU001,A\nU002,B\n'),
             source(tmp_path, 'events', 'k1,field_2\n001,5\n002,8\n')]
    ctx = CoreToolContext(question='List user labels.', datasource_specs=specs, required_columns=['label'])
    agent = OpenAISQLAgent(ExtractionConfig(fast_context_mode='grounded'))
    with patch.object(core_tools, 'load_native_tables', side_effect=AssertionError('Must not reread sources')):
        schema = agent._schema_context(ctx)
        packet = agent._planning_evidence(ctx)
    assert 'join_hints' not in schema
    assert len(schema['tables']) == 2
    assert 'recommended_plan' not in packet and 'column_candidates' not in packet
    assert packet['column_observations']
    assert any(row.get('normalization_sql') for row in packet['relationship_observations'])


def test_format_routing_requires_observed_inclusion_and_a_complete_unique_domain():
    from tableflow.extraction.core.grounded_evidence import has_supported_format_bridge
    base = {'normalization_sql': {'left': 'l', 'right': 'r'}, 'coverage': {
        'left_unique': True, 'left_complete': True, 'left': .4, 'right': 1,
        'right_unique': False, 'right_complete': False}}
    assert has_supported_format_bridge([base])
    assert not has_supported_format_bridge([{**base, 'normalization_sql': None}])
    for update in [{'right': .5}, {'left_complete': False}, {'left_unique': False}]:
        assert not has_supported_format_bridge([{**base, 'coverage': {**base['coverage'], **update}}])


def test_format_adaptive_keeps_the_light_packet_for_raw_keys_and_profiles_once(tmp_path):
    from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent
    from tableflow.extraction.config import ExtractionConfig
    specs = [source(tmp_path, 'users', 'k0,col_1\n1,A\n2,B\n'),
             source(tmp_path, 'events', 'k1,field_2\n1,5\n2,8\n')]
    ctx = CoreToolContext(question='List user labels.', datasource_specs=specs, required_columns=['label'])
    agent = OpenAISQLAgent(ExtractionConfig(fast_context_mode='format_adaptive'))
    with patch.object(core_tools, '_cross_datasource_join_candidates', wraps=_cross_datasource_join_candidates) as collect:
        assert not agent._use_grounded_evidence(ctx)
        after_profile = collect.call_count
        assert not agent._use_grounded_evidence(ctx)
        assert collect.call_count == after_profile
    assert 'join_hints' in agent._schema_context(ctx)
    light = OpenAISQLAgent(ExtractionConfig(fast_context_mode='candidates'))._planning_evidence(ctx)
    adaptive = agent._planning_evidence(ctx)
    assert adaptive == light


def test_format_adaptive_selects_observed_format_evidence_without_using_task_metadata(tmp_path):
    from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent
    from tableflow.extraction.config import ExtractionConfig
    specs = [source(tmp_path, 'users', 'k0,col_1\nU001,A\nU002,B\n'),
             source(tmp_path, 'events', 'k1,field_2\n001,5\n002,8\n')]
    ctx = CoreToolContext(question='List user labels.', datasource_specs=specs, required_columns=['label'])
    agent = OpenAISQLAgent(ExtractionConfig(fast_context_mode='format_adaptive'))
    assert agent._use_grounded_evidence(ctx)
    assert 'join_hints' not in agent._schema_context(ctx)
    assert agent._planning_evidence(ctx) == agent._grounded_evidence(ctx)


def test_format_candidate_survives_higher_lexical_candidates():
    frames = {0: ('entities', pd.DataFrame({'key': ['E001', 'E002', 'E003']})),
              1: ('events', pd.DataFrame({'key': [1, 2, 3], 'other_id': [10, 20, 30]}))}
    candidates = _cross_datasource_join_candidates(frames, sample_values=2)[0]
    candidate = next(row for row in candidates if row.get('normalization_sql'))
    assert candidate['coverage']['comparison'] == 'normalized_candidate'
    assert 'TRY_CAST' in candidate['normalization_sql']['left']


def test_compact_evidence_retains_format_alternative_outside_selected_source_set():
    from tableflow.extraction.core.evidence_policy import compact_planning_evidence
    raw = [{'left': 'a', 'left_column': str(i), 'right': 'b', 'right_column': str(i)} for i in range(6)]
    alternative = {'left': 'entities', 'left_column': 'key', 'right': 'events', 'right_column': 'key',
                   'confidence': .75, 'normalization_sql': {'left': 'expression_l', 'right': 'expression_r'}}
    payload = {'evidence': {'datasources': {'datasource_set_evidence': {'join_candidates': raw},
               'ranked_datasources': [{'join_candidates': [alternative]}]}}}
    compact = compact_planning_evidence(payload, {'aspects': ['datasources']})
    assert len(compact['join_candidates']) == 6
    assert compact['join_candidates'][-1]['normalization_sql'] == alternative['normalization_sql']


def test_reference_name_breaks_measured_tie_between_record_id_and_related_entity_id():
    frames = {0: ('enrollments', pd.DataFrame({'Enrollment_ID': [1, 2], 'Student_ID': [2, 1]})),
              1: ('students', pd.DataFrame({'k1': [1, 2]}))}
    rows = _cross_datasource_join_candidates(frames, sample_values=2)[0]
    assert rows[0]['left_column'] == 'Student_ID'
    assert rows[0]['confidence'] == rows[1]['confidence']
    from tableflow.extraction.core.native_engine import _value_overlap_join_hints
    hints = _value_overlap_join_hints({name: frame for name, frame in frames.values()})
    assert '"Student_ID"' in hints[0]


def test_name_prior_requires_entity_tokens_and_sample_uniqueness():
    assert join_name_prior('orders', 'Customer_ID', 'customers', 'k0', left_unique=False, right_unique=True) == 1
    assert join_name_prior('orders', 'Customer_ID', 'customers', 'k0', left_unique=False, right_unique=False) == 0
    assert join_name_prior('people', 'Person_ID', 'parts', 'k0', left_unique=True, right_unique=True) == 0
    assert join_name_prior('people', 'id', 'employees', 'id', left_unique=True, right_unique=True) == 0


def test_anonymous_fk_can_rank_above_own_id_only_when_support_is_tied():
    frames = {0: ('enrollments', pd.DataFrame({'Enrollment_ID': [1, 2], 'k0': [2, 1]})),
              1: ('students', pd.DataFrame({'k1': [1, 2]}))}
    candidates = _cross_datasource_join_candidates(frames, sample_values=2)[0]
    assert candidates[0]['left_column'] == 'k0'
    assert candidates[0]['confidence'] == candidates[1]['confidence']
    assert candidates[1]['name_role_prior'] == -1
    assert join_name_prior('employees', 'Employee_ID', 'people', 'k0', left_unique=True, right_unique=True) == 0


def test_name_prior_does_not_choose_between_different_source_pairs():
    frames = {0: ('entities', pd.DataFrame({'k0': [1, 2]})),
              1: ('first_snapshot', pd.DataFrame({'a_key': [1, 2], 'b_key': [2, 1]})),
              2: ('later_snapshot', pd.DataFrame({'entity_id': [1, 2], 'spare_key': [2, 1]}))}
    candidates = _cross_datasource_join_candidates(frames, sample_values=2)[0]
    assert candidates[0]['right'] == 'first_snapshot'


def test_native_join_profiles_each_eligible_column_once():
    from tableflow.extraction.core import native_engine
    frames = {'a': pd.DataFrame({'id': [1, 2], 'parent_id': [1, 2]}),
              'b': pd.DataFrame({'id': [1, 2]}), 'c': pd.DataFrame({'id': [1, 2]})}
    with patch.object(native_engine, '_join_value_set', wraps=native_engine._join_value_set) as collect:
        native_engine._value_overlap_join_hints(frames)
    assert collect.call_count == 4


def test_join_profiler_uses_more_than_prompt_examples_and_marks_partial_population():
    frames = {0: ('customers', pd.DataFrame({'k0': range(60)})),
              1: ('orders', pd.DataFrame({'customer_id': list(range(60)) * 4}))}
    candidates = _cross_datasource_join_candidates(frames, sample_values=2)[0]
    match = next(row for row in candidates if row['left_column'] == 'k0' and row['right_column'] == 'customer_id')
    assert match['coverage']['left'] == match['coverage']['right'] == 1
    assert match['coverage']['left_complete'] and not match['coverage']['right_complete']
    assert not match['coverage']['complete']


def test_cached_prefix_does_not_become_a_complete_source_at_128_rows():
    frames = {0: ('parents', pd.DataFrame({'id': range(10)})),
              1: ('children', pd.DataFrame({'parent_id': [i % 10 for i in range(128)]}))}
    candidate = _cross_datasource_join_candidates(frames, sample_values=2,
        source_row_counts={0: 10, 1: 1000})[0][0]
    assert candidate['coverage']['left_complete'] and not candidate['coverage']['right_complete']


def test_candidate_mode_does_not_present_a_heuristic_source_choice_as_a_plan(tmp_path):
    from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent
    from tableflow.extraction.config import ExtractionConfig
    specs = [source(tmp_path, 'items', 'id,label\n1,A\n2,B\n'),
             source(tmp_path, 'events', 'item_id,col_1\n1,5\n2,8\n')]
    ctx = CoreToolContext(question='List item labels above average value.', datasource_specs=specs, required_columns=['label'])
    original = OpenAISQLAgent(ExtractionConfig())._planning_evidence(ctx)
    candidates = OpenAISQLAgent(ExtractionConfig(fast_context_mode='candidates'))._planning_evidence(ctx)
    assert 'recommended_plan' in original and 'recommended_plan' not in candidates
    assert original['join_candidates'] == candidates['join_candidates']
    assert original['column_candidates'] == candidates['column_candidates']


def test_unparseable_ids_remain_in_normalized_coverage_denominator():
    left = sample_key_profile(pd.Series(['C001', 'C002', 'unknown']), 10)
    right = sample_key_profile(pd.Series([1, 2]), 10)
    result = join_sample_evidence(left, right, key_like=True)
    assert result['coverage']['comparison'] == 'normalized_candidate'
    assert result['coverage']['left'] == pytest.approx(0.667)
    assert not result['coverage']['left_unique']


def test_dependencies_include_named_filter_and_aggregate_source(tmp_path):
    specs = [source(tmp_path, 'items', 'item_id,title\n1,A\n2,B\n3,C\n'),
             source(tmp_path, 'reviews', 'item_id,rating\n1,2\n1,4\n2,5\n')]
    plan = datasource_set_plan(specs, question='Find item titles whose rating exceeds the average review rating.',
                               required_columns=['title'], sample_values=2)
    assert {row['name'] for row in plan['selected_datasource_set']} == {'items', 'reviews'}
    assert not plan['query_dependency_coverage']['missing']
    assert 'unverified' in plan['query_dependency_coverage']['scope']
    assert 'strongest coherent' not in core_tools._recommended_plan_evidence(
        column_candidates=[], datasource_plan=plan)['instruction']


def test_literal_values_are_not_table_dependencies():
    result = named_query_dependencies('Find labels containing "reviews".',
        {0: {'table': 'labels', 'columns': ['label']}, 1: {'table': 'reviews', 'columns': ['id']}}, ['label'])
    assert not any(row['label'] == 'table:review' for row in result)


def test_incomplete_plan_reports_missing_named_dependencies(tmp_path):
    specs = [source(tmp_path, 'items', 'item_id,title\n1,A\n2,B\n'),
             source(tmp_path, 'reviews', 'item_id,rating\n1,2\n2,4\n')]
    plan = datasource_set_plan(specs, question='List items above the average review rating.',
                               required_columns=['title'], sample_values=2, top_k=1)
    assert plan['query_dependency_coverage']['missing']
    assert plan['join_path_risk'] != 'low'


def test_empty_plan_is_high_risk():
    plan = datasource_set_plan([], question='List results.', required_columns=['label'], sample_values=2)
    assert plan['join_path_risk'] == 'high'


def test_prepare_context_does_not_rank_the_same_sources_twice(tmp_path):
    specs = [source(tmp_path, 'items', 'item_id,title\n1,A\n')]
    ctx = CoreToolContext(question='List titles.', datasource_specs=specs)
    with patch.object(core_tools, 'rank_datasources', wraps=core_tools.rank_datasources) as rank:
        ctx.prepare_query_context(['datasources'])
        ctx.prepare_query_context(['datasources'])
    assert rank.call_count == 1


@pytest.mark.parametrize('matched', [False, True])
def test_null_result_distinguishes_real_null_and_unmatched_left_join(tmp_path, matched):
    left = source(tmp_path, 'customers', 'id,label\n1,A\n2,B\n')
    right = source(tmp_path, 'details', 'id,note\n' + ('1,\n2,\n' if matched else '3,x\n4,y\n'))
    ctx = CoreToolContext(question='Include customers even without details.', datasource_specs=[left, right])
    result = unpack(ctx.execute_sql('SELECT c.label, d.note FROM customers c LEFT JOIN details d ON c.id=d.id'))
    assert result['success']
    check = result['result_quality']['null_origins'][0]
    assert check['origin'] == ('matched_rows_null' if matched else 'unmatched_left_join')
    assert check['matched_rows'] == (2 if matched else 0)
    assert bool(result['result_quality']['warnings']) is not matched
    assert result['result_quality']['mode'] == 'observe'


def test_all_null_source_without_join_needs_no_probe(tmp_path):
    spec = source(tmp_path, 'details', 'id,note\n1,\n2,\n')
    ctx = CoreToolContext(question='List notes.', datasource_specs=[spec])
    with patch.object(core_tools, 'execute_sql_payload', wraps=core_tools.execute_sql_payload) as execute:
        result = unpack(ctx.execute_sql('SELECT note FROM details'))
    assert execute.call_count == 1
    assert result['result_quality']['null_origins'][0]['source_all_null']
    assert not result['warnings']


def test_same_sql_reuses_probe_but_still_executes_the_actual_query(tmp_path):
    left = source(tmp_path, 'customers', 'id\n1\n')
    right = source(tmp_path, 'details', 'id,note\n2,x\n')
    ctx = CoreToolContext(question='List optional notes.', datasource_specs=[left, right])
    with patch.object(core_tools, 'execute_sql_payload', wraps=core_tools.execute_sql_payload) as execute:
        for _ in range(2):
            assert unpack(ctx.execute_sql('SELECT d.note FROM customers c LEFT JOIN details d ON c.id=d.id'))['success']
    assert execute.call_count == 3


def test_probe_marker_does_not_shadow_a_user_column(tmp_path):
    left = source(tmp_path, 'customers', 'id\n1\n')
    right = source(tmp_path, 'details', 'id,note,__tf_match_0\n1,,\n')
    ctx = CoreToolContext(question='List notes.', datasource_specs=[left, right])
    result = unpack(ctx.execute_sql('SELECT d.note FROM customers c LEFT JOIN details d ON c.id=d.id'))
    assert result['result_quality']['null_origins'][0]['matched_rows'] == 1


def test_failed_optional_probe_does_not_fail_a_valid_query(tmp_path):
    left = source(tmp_path, 'customers', 'id\n1\n')
    right = source(tmp_path, 'details', 'id,note\n2,x\n')
    ctx = CoreToolContext(question='List notes.', datasource_specs=[left, right])
    original = core_tools.execute_sql_payload
    def execute(specs, sql):
        if '__tf_observed' in sql:
            raise RuntimeError('Synthetic diagnostic failure')
        return original(specs, sql)
    with patch.object(core_tools, 'execute_sql_payload', side_effect=execute):
        result = unpack(ctx.execute_sql('SELECT d.note FROM customers c LEFT JOIN details d ON c.id=d.id'))
    assert result['success']
    assert result['result_quality']['probe_status'] == 'unverified'


def test_unsupported_aggregate_scope_does_not_trigger_probe():
    execute = Mock(side_effect=AssertionError('Unexpected probe'))
    result = inspect_null_origins('SELECT MAX(note) AS note FROM details',
        pd.DataFrame({'note': [None]}), [], execute_probe=execute, cache={})
    assert not result
    execute.assert_not_called()
