"""Actual DuckDB binding cross-checks; no model, network or benchmark answers."""

from unittest.mock import patch
import json
import inspect

import duckdb
import pytest

from tableflow.extraction.config import ExtractionConfig
from tableflow.extraction.tools.repair_tools import RepairToolContext, ast_diagnostics


PROFILES = [{'name': 't', 'columns': [{'name': 'id'}, {'name': 'v'}]},
            {'name': 'u', 'columns': [{'name': 'id'}, {'name': 'w'}]}]


@pytest.mark.parametrize('legacy', [False, True])
def test_qualify_signature_compatibility_preserves_real_binding_checks(monkeypatch, legacy):
    from tableflow.extraction.core import sql_binding
    original = sql_binding.qualify
    options = {'infer_schema': False} if 'infer_schema' in inspect.signature(original).parameters else {}
    received = []

    def modern(expression, *, dialect, schema, validate_qualify_columns, allow_partial_qualification):
        received.append('modern')
        return original(expression, dialect=dialect, schema=schema,
                        validate_qualify_columns=validate_qualify_columns,
                        allow_partial_qualification=allow_partial_qualification, **options)

    def older(expression, *, infer_schema, **kwargs):
        assert infer_schema is False
        received.append('legacy')
        return modern(expression, **kwargs)

    monkeypatch.setattr(sql_binding, 'qualify', older if legacy else modern)
    result = ast_diagnostics('WITH c AS (SELECT id FROM t) SELECT c.missing FROM c', PROFILES, [])
    assert result['unknown_columns'] == ['c.missing']
    assert received == (['legacy', 'modern'] if legacy else ['modern'])


@pytest.fixture(autouse=True)
def no_network():
    with patch('requests.sessions.Session.request', side_effect=AssertionError('No network')):
        yield


@pytest.fixture
def database():
    with duckdb.connect(':memory:') as db:
        db.execute('CREATE TABLE t AS SELECT 1 AS id, 10 AS v')
        db.execute('CREATE TABLE u AS SELECT 1 AS id, 20 AS w')
        yield db


@pytest.mark.parametrize('sql', [
    'WITH c AS (SELECT id,v FROM t) SELECT c.id FROM c',
    'SELECT x.id FROM (SELECT id FROM t) x',
    'SELECT v+1 AS total FROM t ORDER BY total',
    'SELECT id FROM t JOIN u USING(id)',
    'SELECT id FROM t a JOIN t b USING(id)',
    'WITH c AS (SELECT * FROM t) SELECT c.id FROM c',
    'WITH c(a,b) AS (SELECT id,v FROM t) SELECT c.a FROM c',
    'SELECT x.renamed FROM (SELECT id FROM t) x(renamed)',
    'WITH c AS (SELECT id FROM t UNION ALL SELECT id FROM u) SELECT c.id FROM c',
    'WITH a AS (SELECT x.v FROM t x), b AS (SELECT x.w FROM u x) SELECT * FROM a,b',
    'SELECT a.id FROM t a WHERE EXISTS (SELECT 1 FROM u b WHERE b.id=a.id)',
    'SELECT a.id, (SELECT max(w) FROM u WHERE u.id=a.id) AS max_w FROM t a',
    'SELECT v+1 AS total FROM t WHERE total>0',
    'SELECT id, count(*) AS n FROM t GROUP BY id HAVING n>0 ORDER BY n',
    'SELECT row_number() OVER (ORDER BY id) AS rn FROM t QUALIFY rn=1',
    'WITH a AS (SELECT id FROM t), b AS (SELECT id FROM a) SELECT b.id FROM b',
    'WITH t AS (SELECT id,w FROM u) SELECT t.w FROM t',
    'SELECT a.id,b.id FROM t a JOIN t b ON a.id=b.id',
    'SELECT "t"."ID" FROM t',
    'SELECT id FROM t JOIN u USING(id) JOIN t z ON z.id=t.id',
    'SELECT id FROM t NATURAL JOIN u',
    'SELECT (SELECT id) AS id FROM t',
    'SELECT x.id FROM (SELECT t.* FROM t) x',
    'SELECT q.id FROM t, LATERAL (SELECT t.id) q',
    'WITH RECURSIVE c(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM c WHERE n<3) SELECT c.n FROM c',
    'SELECT x."sum(v)" FROM (SELECT sum(v) FROM t) x',
])
def test_valid_bindings_are_not_rejected(database, sql):
    database.execute(sql).fetchall()
    diagnostic = ast_diagnostics(sql, PROFILES, [])
    assert not diagnostic['blocking_issues'], diagnostic


@pytest.mark.parametrize(('sql', 'issue'), [
    ('SELECT x.id FROM t', 'unbound_table_qualifiers'),
    ('SELECT t.missing FROM t', 'unknown_columns'),
    ('SELECT missing FROM t', 'unknown_columns'),
    ('SELECT id FROM t JOIN u ON t.id=u.id', 'ambiguous_unqualified_columns'),
    ('SELECT id FROM t a JOIN t b ON a.id=b.id', 'ambiguous_unqualified_columns'),
    ('WITH c AS (SELECT id FROM t) SELECT c.v FROM c', 'unknown_columns'),
    ('WITH c AS (SELECT missing FROM t) SELECT c.missing FROM c', 'unknown_columns'),
    ('SELECT x.v FROM (SELECT id FROM t) x', 'unknown_columns'),
    ('SELECT v FROM u', 'unknown_columns'),
    ('SELECT id FROM nowhere', 'unknown_tables'),
    ('WITH c AS (SELECT id FROM t) SELECT c.id FROM u', 'unbound_table_qualifiers'),
    ('SELECT u.id FROM t WHERE EXISTS (SELECT 1 FROM u)', 'unbound_table_qualifiers'),
])
def test_invalid_bindings_still_block(database, sql, issue):
    with pytest.raises(duckdb.Error):
        database.execute(sql).fetchall()
    assert issue in ast_diagnostics(sql, PROFILES, [])['blocking_issues']


def test_diagnostics_do_not_mutate_sql_or_add_model_work(database):
    sql = 'WITH c AS (SELECT id FROM t) SELECT c.id FROM c'
    before = database.execute(sql).fetchall()
    assert ast_diagnostics(sql, PROFILES, ['id'])['safe_read_only']
    assert database.execute(sql).fetchall() == before


def test_read_only_safety_is_not_relaxed():
    assert 'not_read_only' in ast_diagnostics('DELETE FROM t', PROFILES, [])['blocking_issues']


def test_quoted_qualified_identifier_is_not_treated_as_two_identifiers(database):
    sql = 'SELECT "t.id" FROM t'
    with pytest.raises(duckdb.Error):
        database.execute(sql)
    report = ast_diagnostics(sql, PROFILES, [])
    assert report['unknown_columns'] == ['t.id (quoted qualified identifier)']


def repair_context(tmp_path):
    file = tmp_path / 'orders.csv'
    file.write_text('id,amount\n1,10\n2,20\n', encoding='ascii')
    return RepairToolContext(question='Return every order id.',
        datasource_specs=[{'type': 'csv', 'connection_config': {
            'file_path': str(file), 'table_name': 'orders'}}],
        required_columns=['id'],
        config=ExtractionConfig(repair_max_evidence_calls=0),
        fast_result={'success': False, 'last_sql': 'SELECT bad.id FROM orders',
                     'error': 'Unknown table alias bad.'}, escalation_reasons=['fast_execution_failed'])


def test_cte_repair_reaches_real_execution_with_unchanged_data(tmp_path):
    context = repair_context(tmp_path)
    sql = 'WITH eligible AS (SELECT id FROM orders) SELECT eligible.id FROM eligible'
    response = context.submit_repair(sql, 'The old alias was not defined.', ['Use the declared CTE alias.'])
    body = json.loads(response['content'][0]['text'])
    assert body['success'], body
    assert context.core.last_success['data'] == [{'id': 1}, {'id': 2}]
    assert context.submission_count == 1 and context.static_rejection_count == 0
    assert body['sql'] == sql


def test_unsupported_binding_still_must_pass_real_executor(tmp_path):
    context = repair_context(tmp_path)
    sql = 'SELECT function_that_does_not_exist(id) AS id FROM orders'
    response = context.submit_repair(sql, 'Test the executor boundary.', ['Use a proposed function.'])
    body = json.loads(response['content'][0]['text'])
    assert not body['success']
    assert context.core.last_success is None
    assert context.submission_count == 1


def test_true_cte_binding_failure_is_rejected_before_execution(tmp_path):
    context = repair_context(tmp_path)
    sql = 'WITH eligible AS (SELECT id FROM orders) SELECT eligible.amount AS id FROM eligible'
    body = json.loads(context.submit_repair(sql, 'Check the visible columns.',
        ['Reference a column absent from the CTE.'])['content'][0]['text'])
    assert body['error_type'] == 'repair_static_validation_failed'
    assert context.submission_count == 0 and context.static_rejection_count == 1
