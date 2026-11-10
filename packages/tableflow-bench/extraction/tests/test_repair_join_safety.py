"""Repair must not invent identity relationships or discard join predicates."""

import json
from unittest.mock import patch

import pandas as pd
import pytest
import sqlglot
from sqlglot import exp

from tableflow.extraction.config import ExtractionConfig
from tableflow.extraction.core.native_engine import execute_native_sql
from tableflow.extraction.tools.repair_tools import RepairToolContext, _format_join_evidence, _join_norm


@pytest.fixture(autouse=True)
def no_network():
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Network forbidden')):
        yield


def context(tmp_path, left, right, sql):
    specs = []
    for name, frame in [('orders', left), ('customers', right)]:
        path = tmp_path / (name + '.csv')
        frame.to_csv(path, index=False)
        specs.append({'name': name, 'type': 'csv', 'connection_config': {
            'table_name': name, 'file_path': str(path)}})
    return RepairToolContext(question='Return names for orders with amount above 10.',
        datasource_specs=specs, required_columns=['name'], config=ExtractionConfig(),
        fast_result={'last_sql': sql, 'success': True, 'query_result_data': {'data': [], 'row_count': 0}},
        escalation_reasons=['empty_result'])


def test_disjoint_sequences_do_not_establish_a_relationship(tmp_path):
    left = pd.DataFrame({'customer_id': [12001, 12002, 12003]})
    right = pd.DataFrame({'id': [17001, 17002, 17003], 'name': ['Ada', 'Bo', 'Cy']})
    ctx = context(tmp_path, left, right, 'SELECT c.name FROM orders o JOIN customers c ON o.customer_id=c.id')
    assert _format_join_evidence(left.customer_id, 'customer_id', right.id, 'id', 'orders', 'customers') is None
    assert ctx._measure_join('orders', 'customer_id', 'customers', 'id')['support'] == 'none'
    assert not ctx._join_alternatives(exclude=set())
    response = json.loads(ctx.explain_empty_result(ctx.packet.normalized_sql)['content'][0]['text'])
    assert response['generated_candidate_count'] == 0


def test_format_repair_retains_aliases_compound_on_and_filter(tmp_path):
    left = pd.DataFrame({'customer_id': ['C001', 'C002', 'C003'], 'tenant': ['x', 'y', 'x'], 'amount': [20, 30, 5]})
    right = pd.DataFrame({'id': [1, 2, 3], 'tenant': ['x', 'x', 'x'], 'name': ['Ada', 'Bo', 'Cy']})
    sql = 'SELECT c.name AS name FROM orders o JOIN customers c ON o.customer_id=c.id AND o.tenant=c.tenant WHERE o.amount>10'
    ctx = context(tmp_path, left, right, sql)
    repairs = ctx._repair_join_candidates(source_tool='explain_empty_result')
    repaired = next(row['sql'] for row in repairs if row['operation'] == 'normalize_join_keys')
    tree = sqlglot.parse_one(repaired, dialect='duckdb')
    assert tree.args['where'] is not None
    assert any(pair.sql() == 'o.tenant = c.tenant' for pair in tree.find_all(exp.EQ))
    assert 'regexp_extract' in repaired.lower() and ' - ' not in repaired
    result = execute_native_sql(ctx.datasource_specs, repaired)
    assert result.to_dict(orient='records') == [{'name': 'Ada'}]


@pytest.mark.parametrize('values', [['C001', 'D002', 'C003'], ['C001', 'C01', 'C002']])
def test_mixed_domains_and_collisions_are_not_normalized(values):
    assert _format_join_evidence(pd.Series(values), 'customer_id', pd.Series([1, 2, 3]),
                                 'id', 'orders', 'customers') is None


def test_large_integer_ids_do_not_collapse_via_binary_float():
    assert _join_norm('9007199254740992') != _join_norm('9007199254740993')
    assert _join_norm('Name') != _join_norm('name')


def test_padding_requires_explicit_format_normalization(tmp_path):
    ctx = context(tmp_path, pd.DataFrame({'customer_id': ['001', '002', '003']}),
                  pd.DataFrame({'id': ['1', '2', '3'], 'name': ['Ada', 'Bo', 'Cy']}),
                  'SELECT c.name FROM orders o JOIN customers c ON o.customer_id=c.id')
    # Direct frame injection preserves the VARCHAR types used by a database.
    ctx._frames = {'orders': pd.DataFrame({'customer_id': ['001', '002', '003']}),
                   'customers': pd.DataFrame({'id': ['1', '2', '3'], 'name': ['Ada', 'Bo', 'Cy']})}
    evidence = ctx._measure_join('orders', 'customer_id', 'customers', 'id')
    assert evidence['support_type'] == 'format_normalized_key_overlap'
    assert 'regexp_extract' in evidence['normalization_expression']


def test_numeric_overlap_alternative_is_not_automatically_recommended(tmp_path):
    ctx = context(tmp_path, pd.DataFrame({'customer_id': [1001, 1002, 1003], 'invoice_id': [1, 2, 3]}),
                  pd.DataFrame({'id': [2001, 2002, 2003], 'amount': [1, 2, 3], 'name': ['Ada', 'Bo', 'Cy']}),
                  'SELECT c.name FROM orders o JOIN customers c ON o.customer_id=c.id')
    result = json.loads(ctx.explain_empty_result(ctx.packet.normalized_sql)['content'][0]['text'])
    assert result['candidate_repairs']
    assert not result['recommended_candidate_id']
