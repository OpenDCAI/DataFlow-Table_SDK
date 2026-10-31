from copy import deepcopy

import duckdb
import pytest
import sqlglot
from sqlglot import exp

from tableflow.extraction.core.join_fanout import join_fanout_plan, inspect_join_fanout


@pytest.fixture
def db():
    with duckdb.connect(config={'enable_external_access': 'false', 'threads': '1'}) as connection:
        connection.execute('CREATE TABLE a(id INTEGER, k INTEGER, v INTEGER)')
        connection.execute('INSERT INTO a VALUES (1,10,1),(1,10,1),(2,20,2),(3,NULL,3),(4,40,4)')
        connection.execute('CREATE TABLE b(k INTEGER, v INTEGER, z INTEGER)')
        connection.execute('INSERT INTO b VALUES (10,1,100),(10,2,101),(20,2,200),(NULL,3,300)')
        connection.execute('CREATE TABLE c(z INTEGER)')
        connection.execute('INSERT INTO c VALUES (100),(100),(200)')
        yield connection


def execute(db, sql):
    cursor = db.execute(sql)
    columns = [item[0] for item in cursor.description]
    return {'data': [dict(zip(columns, row)) for row in cursor.fetchall()]}


def observe(db, sql):
    result = inspect_join_fanout(sql, execute_probe=lambda query: execute(db, query), cache={})
    assert result['status'] == 'observed'
    assert result['model_calls'] == 0 and result['additional_data_queries'] == 1
    return result


@pytest.mark.parametrize('kind,joined', [('LEFT', 7), ('INNER', 5)])
def test_duplicate_left_rows_and_sql_null_semantics(db, kind, joined):
    result = observe(db, f'SELECT * FROM a {kind} JOIN b ON a.k=b.k')
    assert result['edges'][0]['counts'] == {'left_rows': 5, 'matched_left_rows': 3,
        'multiplied_left_rows': 2, 'max_right_matches': 2, 'joined_rows': joined}
    assert len(result['warnings']) == 1
    assert 'legitimate' in result['warnings'][0] and 'not an automatic' in result['warnings'][0]
    assert not result['business_correctness_certified']


def test_composite_keys_are_grouped_jointly_and_nulls_do_not_match(db):
    result = observe(db, 'SELECT * FROM a LEFT JOIN b ON (b.k=a.k AND (a.v=b.v))')
    assert result['edges'][0]['counts'] == {'left_rows': 5, 'matched_left_rows': 3,
        'multiplied_left_rows': 0, 'max_right_matches': 1, 'joined_rows': 5}
    assert result['warnings'] == []


def test_prior_join_prefix_preserves_expansion_and_unmatched_rows(db):
    result = observe(db, 'SELECT * FROM a LEFT JOIN b ON a.k=b.k LEFT JOIN c ON b.z=c.z')
    assert result['edges'][0]['counts']['joined_rows'] == 7
    assert result['edges'][1]['counts'] == {'left_rows': 7, 'matched_left_rows': 3,
        'multiplied_left_rows': 2, 'max_right_matches': 2, 'joined_rows': 9}
    assert result['edges'][1]['left_aliases'] == ['a', 'b']


def test_prior_inner_join_reduces_prefix_before_next_edge(db):
    result = observe(db, 'SELECT * FROM a INNER JOIN b ON a.k=b.k INNER JOIN c ON b.z=c.z')
    assert result['edges'][1]['counts'] == {'left_rows': 5, 'matched_left_rows': 3,
        'multiplied_left_rows': 2, 'max_right_matches': 2, 'joined_rows': 5}


def test_pre_where_pre_group_semantics_ignore_projection_filters_and_limit(db):
    sql = 'SELECT CURRENT_TIMESTAMP,COUNT(*) FROM a LEFT JOIN b ON a.k=b.k WHERE a.id<0 GROUP BY a.id LIMIT 0'
    result = observe(db, sql)
    assert result['edges'][0]['counts']['left_rows'] == 5
    assert result['edges'][0]['counts']['joined_rows'] == 7
    assert 'before WHERE' in result['scope']


@pytest.mark.parametrize('empty_side,kind,left,joined', [
    ('a','LEFT',0,0), ('a','INNER',0,0), ('b','LEFT',5,5), ('b','INNER',5,0),
])
def test_zero_rows(db, empty_side, kind, left, joined):
    db.execute('DELETE FROM ' + empty_side)
    counts = observe(db, f'SELECT * FROM a {kind} JOIN b ON a.k=b.k')['edges'][0]['counts']
    assert counts == {'left_rows': left, 'matched_left_rows': 0, 'multiplied_left_rows': 0,
                      'max_right_matches': 0, 'joined_rows': joined}


def test_same_right_key_constrained_by_two_left_aliases(db):
    result = observe(db, 'SELECT * FROM a x JOIN a y ON x.id=y.id '
                         'LEFT JOIN b ON b.k=x.k AND b.k=y.k')
    actual = db.execute('SELECT COUNT(*) FROM a x JOIN a y ON x.id=y.id '
                        'LEFT JOIN b ON b.k=x.k AND b.k=y.k').fetchone()[0]
    assert result['edges'][1]['counts']['joined_rows'] == actual


def test_plan_caps_edges_but_validates_later_joins(db):
    sql = 'SELECT * FROM a x LEFT JOIN a y ON x.id=y.id LEFT JOIN a z ON z.id=y.id LEFT JOIN a w ON w.id=z.id LEFT JOIN a t ON t.id=w.id'
    plan = join_fanout_plan(sql)
    assert len(plan['edges']) == 3 and plan['unchecked_join_count'] == 1
    assert len(execute(db, plan['probe_sql'])['data']) == 3
    assert len(join_fanout_plan(sql, maximum_joins=1)['edges']) == 1
    assert join_fanout_plan(sql + ' CROSS JOIN b')['status'] == 'unsupported'


@pytest.mark.parametrize('sql', [
    'WITH x AS (SELECT * FROM a) SELECT * FROM x JOIN b ON x.k=b.k',
    'SELECT * FROM (SELECT * FROM a) x JOIN b ON x.k=b.k',
    'SELECT * FROM a JOIN b ON a.k=b.k WHERE EXISTS(SELECT 1)',
    'SELECT * FROM other.a JOIN b ON a.k=b.k',
    'SELECT * FROM db.main.a JOIN b ON a.k=b.k',
    "SELECT * FROM read_parquet('x.parquet') a JOIN b ON a.k=b.k",
    'SELECT * FROM "x.parquet" a JOIN b ON a.k=b.k',
    'SELECT * FROM "C:\\data\\input" a JOIN b ON a.k=b.k',
    'SELECT * FROM range(5) a JOIN b ON a.range=b.k',
    'SELECT * FROM a JOIN b USING(k)', 'SELECT * FROM a NATURAL JOIN b',
    'SELECT * FROM a RIGHT JOIN b ON a.k=b.k', 'SELECT * FROM a FULL JOIN b ON a.k=b.k',
    'SELECT * FROM a CROSS JOIN b', 'SELECT * FROM a,b',
    'SELECT * FROM a JOIN b ON a.k=b.k OR a.v=b.v',
    'SELECT * FROM a JOIN b ON a.k=b.k AND b.v>0',
    'SELECT * FROM a JOIN b ON ABS(a.k)=b.k',
    'SELECT * FROM a JOIN b ON CAST(a.k AS INTEGER)=b.k',
    'SELECT * FROM a JOIN b ON a.k IS NOT DISTINCT FROM b.k',
    'SELECT * FROM a JOIN b ON k=b.k', 'SELECT * FROM a JOIN b ON unknown.k=b.k',
    'SELECT * FROM a JOIN b ON b.k=b.v',
    'SELECT * FROM a x JOIN b x ON x.k=x.k',
    'SELECT * FROM a AS x(k) JOIN b ON x.k=b.k',
    'SELECT * FROM a JOIN b ON a.k=b.k; DELETE FROM a',
    'DELETE FROM a RETURNING *', 'SELECT * INTO new_table FROM a JOIN b ON a.k=b.k',
    'SELECT * FROM a UNION ALL SELECT * FROM a', 'SELECT * FROM a',
    'SELECT * FROM a TABLESAMPLE BERNOULLI(10 PERCENT) JOIN b ON a.k=b.k',
])
def test_unsupported_queries_do_not_call_executor(sql):
    calls = []
    result = inspect_join_fanout(sql, execute_probe=lambda query: calls.append(query), cache={})
    assert result['status'] == 'unsupported' and result['edges'] == []
    assert not calls and result['additional_data_queries'] == 0


@pytest.mark.parametrize('cap', [0, 4, True, None, 1.5])
def test_invalid_caps_are_refused(cap):
    assert join_fanout_plan('SELECT * FROM a JOIN b ON a.k=b.k', maximum_joins=cap)['status'] == 'unsupported'


def test_identifier_quoting_and_generated_cte_name_collision(db):
    db.execute('CREATE TABLE "__tf_jf_left_0"("strange key" INTEGER)')
    db.execute('INSERT INTO "__tf_jf_left_0" VALUES (10)')
    result = observe(db, 'SELECT * FROM "__tf_jf_left_0" AS "left alias" '
                         'JOIN main.b AS "right alias" ON "left alias"."strange key"="right alias".k')
    assert result['edges'][0]['counts']['joined_rows'] == 2


def test_single_count_query_is_cached_and_does_not_modify_inputs(db):
    sql = 'SELECT * FROM a LEFT JOIN b ON a.k=b.k LEFT JOIN c ON b.z=c.z'
    before = {name: db.execute('SELECT * FROM ' + name).fetchall() for name in ['a','b','c']}
    cache, calls = {}, []
    def callback(query):
        calls.append(query)
        trees = sqlglot.parse(query, read='duckdb')
        assert len(trees) == 1 and isinstance(trees[0], exp.Query)
        assert not any(isinstance(node, (exp.DDL, exp.DML, exp.Into, exp.Command)) for node in trees[0].walk())
        return execute(db, query)
    first = inspect_join_fanout(sql, execute_probe=callback, cache=cache)
    saved = deepcopy(first['edges'])
    first['edges'][0]['counts']['left_rows'] = 999
    second = inspect_join_fanout(sql, execute_probe=callback, cache=cache)
    assert len(calls) == 1 and second['additional_data_queries'] == 0 and second['edges'] == saved
    assert before == {name: db.execute('SELECT * FROM ' + name).fetchall() for name in before}


def test_timeout_cached_as_unverified_without_leaking_error_text():
    calls, cache = [], {}
    def callback(query):
        calls.append(query)
        raise TimeoutError('SECRET_PATH')
    sql = 'SELECT * FROM a JOIN b ON a.k=b.k'
    first = inspect_join_fanout(sql, execute_probe=callback, cache=cache)
    second = inspect_join_fanout(sql, execute_probe=callback, cache=cache)
    assert first['status'] == second['status'] == 'unverified' and len(calls) == 1
    assert 'SECRET' not in str(first) and first['reason'] == 'TimeoutError'


@pytest.mark.parametrize('rows', [[], [{'edge_index': 99}],
    [{'edge_index': 0, 'left_rows': True, 'matched_left_rows': 0, 'multiplied_left_rows': 0,
      'max_right_matches': 0, 'joined_rows': 0}],
    [{'edge_index': 0, 'left_rows': 1, 'matched_left_rows': 2, 'multiplied_left_rows': 0,
      'max_right_matches': 1, 'joined_rows': 2}],
])
def test_malformed_count_responses_are_unverified(rows):
    result = inspect_join_fanout('SELECT * FROM a JOIN b ON a.k=b.k',
                                 execute_probe=lambda query: {'data': rows}, cache={})
    assert result['status'] == 'unverified' and not result['edges'] and not result['warnings']
