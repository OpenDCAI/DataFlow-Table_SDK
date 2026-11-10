"""Role coverage and scoped join diagnostics are observations, never SQL rewrites."""

import json
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd
import pytest

from tableflow.extraction.core.repair_policy import role_evidence, observe_join_expressions, rank_role_joins


def context(sql, samples, question='Return staff names for the cheapest product', required=('last_name',)):
    return SimpleNamespace(packet=SimpleNamespace(normalized_sql=sql), question=question,
        required_columns=list(required), core=SimpleNamespace(profile_samples=samples,
            schema_context={'tables': [{'name': table, 'rows': len(frame),
                'columns': [{'name': str(column)} for column in frame.columns]} for table, frame in samples.items()]}))


@pytest.fixture(autouse=True)
def offline():
    with patch('requests.sessions.Session.request', side_effect=AssertionError('No model/network in tests')):
        yield


def test_output_filter_and_key_cannot_be_drowned_by_one_verbose_table():
    samples = {'complaints': pd.DataFrame({**{f'complaint_field_{i}': ['x'] * 3 for i in range(20)}, 'staff_id': [1, 2, 3]}),
        'staff': pd.DataFrame({'staff_id': [1, 2, 3], 'last_name': ['A', 'B', 'C']}),
        'products': pd.DataFrame({'product_id': [1, 2, 3], 'price': [10, 5, 20]})}
    c = context('SELECT s.last_name FROM staff s JOIN complaints c ON s.staff_id=c.staff_id', samples)
    packet = role_evidence(c)
    assert len(packet['evidence']) <= 8
    assert any(row['column'] == 'last_name' for row in packet['evidence'])
    assert any(row['column'] == 'price' for row in packet['evidence'])
    assert all(sum(row['table'] == table for row in packet['evidence']) <= 2 for table in samples)
    assert role_evidence(c) is packet


def test_generic_name_cannot_evict_explicit_opaque_output_binding():
    samples = {'staff_rows': pd.DataFrame({'col_11': ['A', 'B', 'C'], 'k0': [1, 2, 3]}),
        'products': pd.DataFrame({'product_name': ['X', 'Y', 'Z'], 'price': [10, 20, 30]}),
        'misc': pd.DataFrame({'name': ['M', 'N', 'O']})}
    c = context('SELECT s.col_11 AS last_name FROM staff_rows s', samples)
    packet = role_evidence(c)
    assert packet['evidence'][0]['column'] == 'col_11'
    assert 'output' in packet['evidence'][0]['roles']
    assert all('output' not in row['roles'] for row in packet['evidence'] if row['column'] in {'name', 'product_name'})


def test_duplicate_source_search_keeps_budget_for_a_different_diagnostic(tmp_path):
    from tableflow.extraction.config import ExtractionConfig
    from tableflow.extraction.tools.core_tools import CoreToolContext
    from tableflow.extraction.tools.repair_tools import RepairToolContext
    file = tmp_path / 'items.csv'
    file.write_text('id,price\n1,10\n2,20\n', encoding='utf-8')
    specs = [{'name': 'items', 'type': 'csv', 'connection_config': {'file_path': str(file), 'table_name': 'items'}}]
    core = CoreToolContext(question='Return the cheapest item.', datasource_specs=specs, semantic_observation_mode='review')
    core.execute_sql('SELECT id FROM items')
    fast = {'success': True, 'last_sql': core.last_sql, 'query_result_data': core.last_success, 'sql_history': core.sql_history}
    c = RepairToolContext(question=core.question, datasource_specs=specs, required_columns=[], fast_result=fast,
        escalation_reasons=['semantic_observation_review_required'],
        config=ExtractionConfig(repair_policy_mode='adaptive_evidence', repair_max_evidence_calls=2))
    c.inspect_repair_evidence()
    assert c.evidence_calls == 1
    duplicate = c.inspect_repair_evidence('source_search')
    payload = json.loads(duplicate['content'][0]['text'])
    assert payload['cached'] and payload['remaining_evidence_calls'] == 1
    assert c.evidence_calls == 1 and len(json.dumps(payload)) < 1000


def test_budget_bounds_are_declared_and_prior_sql_is_not_proof():
    samples = {f'table_{i}': pd.DataFrame({'id': range(200), 'last_name': ['A'] * 200}) for i in range(15)}
    packet = role_evidence(context('SELECT last_name FROM table_14', samples))
    assert packet['search_scope']['tables'] == 12 and packet['search_scope']['truncated']
    assert packet['search_scope']['max_rows'] == 128
    assert any(row['table'] == 'table_14' and row['binding_basis'] == 'previous_sql_not_verified' for row in packet['evidence'])


def test_actual_expression_reports_null_loss_collision_and_sample_fanout():
    samples = {'a': pd.DataFrame({'k': ['A1', 'B1', 'bad']}), 'b': pd.DataFrame({'id': [1, 2]})}
    sql = "SELECT * FROM a JOIN b ON TRY_CAST(regexp_extract(a.k, '[0-9]+', 0) AS INTEGER)=b.id"
    rows = observe_join_expressions(context(sql, samples))
    assert rows[0]['status'] == 'sample_observed'
    assert rows[0]['sides'][0]['converted_nulls'] == 1
    assert rows[0]['sides'][0]['normalization_collision_keys'] == 1
    assert rows[0]['sample_join_rows'] == 2
    assert 'NOT the actual' in rows[0]['scope']


def test_cte_shadow_is_not_resolved_as_physical_table():
    sql = 'WITH a AS (SELECT 99 AS id) SELECT * FROM a JOIN b ON a.id=b.id'
    rows = observe_join_expressions(context(sql, {'a': pd.DataFrame({'id': [1]}), 'b': pd.DataFrame({'id': [1]})}))
    assert rows[0]['status'] == 'unverified' and 'sample_join_rows' not in rows[0]


def test_nested_on_predicate_does_not_use_outer_alias_bindings():
    sql = 'SELECT * FROM a JOIN b ON EXISTS (SELECT 1 FROM c a JOIN d b ON a.id=b.id)'
    samples = {name: pd.DataFrame({'id': values}) for name, values in
               [('a', [1]), ('b', [1]), ('c', [2]), ('d', [3])]}
    reports = observe_join_expressions(context(sql, samples))
    assert len(reports) == 1
    assert reports[0]['sides'][0]['table'] == 'c' and reports[0]['sides'][1]['table'] == 'd'
    assert reports[0]['sample_join_rows'] == 0


def test_unknown_function_and_disjunction_abstain():
    samples = {'a': pd.DataFrame({'id': [1]}), 'b': pd.DataFrame({'id': [1]})}
    for sql in ['SELECT * FROM a JOIN b ON imaginary(a.id)=b.id',
                'SELECT * FROM a JOIN b ON a.id=b.id OR a.id=2']:
        rows = observe_join_expressions(context(sql, samples))
        assert all(row['status'] == 'unverified' for row in rows)


def test_large_join_uses_bounded_counters_not_dataframe_merge():
    c = context('SELECT * FROM a JOIN b ON a.id=b.id',
        {'a': pd.DataFrame({'id': [1] * 10000}), 'b': pd.DataFrame({'id': [1] * 10000})})
    with patch('pandas.DataFrame.merge', side_effect=AssertionError('No dense join')):
        rows = observe_join_expressions(c)
    assert rows[0]['sample_join_rows'] == 128 * 128


def test_role_name_conflicts_are_ranked_not_declared_invalid():
    c = context('SELECT * FROM staff', {'staff': pd.DataFrame({'staff_id': [1], 'last_name': ['A']})})
    rows = rank_role_joins(c, [
        {'left': 'complaints.customer_id', 'right': 'staff.staff_id', 'rank_score': 20},
        {'left': 'complaints.staff_id', 'right': 'staff.staff_id', 'rank_score': 20}])
    assert rows[0]['left'] == 'complaints.staff_id'
    assert rows[1]['role_name_conflict']
    assert all(row['relationship_status'] == 'value_evidence_only_not_declared_fk' for row in rows)
