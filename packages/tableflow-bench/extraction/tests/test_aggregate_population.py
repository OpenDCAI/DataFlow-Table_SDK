import duckdb
import pytest

from tableflow.extraction.core.aggregate_population import (cross_metric_filter_plan, inspect_aggregate_population,
                                                          independent_average_candidate)


@pytest.fixture
def database():
    with duckdb.connect() as db:
        db.execute('CREATE TABLE scores(person INTEGER, x DOUBLE, y DOUBLE, active BOOLEAN)')
        db.execute('INSERT INTO scores VALUES(1,8,4,true),(1,2,NULL,true),(1,NULL,10,true),(2,9,9,false)')
        yield db


def executor(db, calls):
    def execute(sql):
        calls.append(sql)
        cursor = db.execute(sql)
        names = [row[0] for row in cursor.description]
        return {'data': [dict(zip(names, row)) for row in cursor.fetchall()]}
    return execute


def test_two_independent_averages_lose_each_others_available_values(database):
    sql = 'SELECT person, AVG(x), AVG(y) FROM scores WHERE x IS NOT NULL AND y IS NOT NULL AND active GROUP BY person'
    before = database.execute(sql).fetchall()
    calls = []
    report = inspect_aggregate_population(sql, execute_probe=executor(database, calls), cache={})
    assert report['lost_non_null_contributions'] == {'x': 1, 'y': 1}
    assert len(calls) == 1 and report['warnings'] and report['model_calls'] == 0
    assert database.execute(sql).fetchall() == before == [(1, 8.0, 4.0)]


def test_cte_column_lineage_and_non_metric_filters_are_preserved(database):
    sql = ('WITH input AS (SELECT s.person, s.x AS a, s.y AS b FROM scores s '
           'WHERE s.x IS NOT NULL AND s.y IS NOT NULL AND s.active), '
           'means AS (SELECT person, ROUND(AVG(a),2) AS ax, AVG(b) AS by FROM input GROUP BY person) '
           'SELECT * FROM means')
    report = inspect_aggregate_population(sql, execute_probe=executor(database, []), cache={})
    assert report['lost_non_null_contributions'] == {'a': 1, 'b': 1}


def test_one_shared_filter_can_still_discard_the_other_metrics_rows(database):
    sql = 'SELECT AVG(x), AVG(y) FROM scores WHERE x IS NOT NULL AND active'
    report = inspect_aggregate_population(sql, execute_probe=executor(database, []), cache={})
    assert report['lost_non_null_contributions'] == {'x': 0, 'y': 1}


@pytest.mark.parametrize('sql', [
    'SELECT AVG(x) FROM scores WHERE x IS NOT NULL',
    'SELECT AVG(x), AVG(y) FROM scores WHERE active',
    'SELECT AVG(x) FILTER(WHERE active), AVG(y) FROM scores WHERE x IS NOT NULL',
    'SELECT AVG(DISTINCT x), AVG(y) FROM scores WHERE x IS NOT NULL',
    'WITH q AS (SELECT * FROM scores WHERE x IS NOT NULL) SELECT AVG(x),AVG(y) FROM q',
    'WITH q(a,b) AS (SELECT x,y FROM scores WHERE x IS NOT NULL) SELECT AVG(a),AVG(b) FROM q',
])
def test_unsupported_or_irrelevant_scopes_make_no_query(sql):
    assert cross_metric_filter_plan(sql) is None
    assert inspect_aggregate_population(sql, execute_probe=lambda _: pytest.fail('No query'), cache={}) == {}


def test_identical_input_context_caches_counts_not_a_second_probe(database):
    calls, cache = [], {}
    sql = 'SELECT AVG(x), AVG(y) FROM scores WHERE x IS NOT NULL AND y IS NOT NULL'
    first = inspect_aggregate_population(sql, execute_probe=executor(database, calls), cache=cache)
    second = inspect_aggregate_population(sql, execute_probe=executor(database, calls), cache=cache)
    assert first == second and len(calls) == 1


def test_timeout_is_unverified_without_query_retry():
    calls, cache = [], {}
    def timeout(sql):
        calls.append(sql)
        raise TimeoutError('probe budget')
    sql = 'SELECT AVG(x), AVG(y) FROM scores WHERE x IS NOT NULL'
    report = inspect_aggregate_population(sql, execute_probe=timeout, cache=cache)
    assert report['probe_status'] == 'unverified' and not report['warnings']
    inspect_aggregate_population(sql, execute_probe=timeout, cache=cache)
    assert len(calls) == 1


def test_no_loss_does_not_create_a_warning(database):
    sql = 'SELECT AVG(x), AVG(y) FROM scores WHERE x IS NOT NULL AND y IS NOT NULL AND NOT active'
    report = inspect_aggregate_population(sql, execute_probe=executor(database, []), cache={})
    assert not any(report['lost_non_null_contributions'].values()) and not report['warnings']


def test_explicit_complete_case_population_is_observed_but_never_rewritten(database):
    sql = 'SELECT AVG(x),AVG(y) FROM scores WHERE x IS NOT NULL AND y IS NOT NULL'
    before = database.execute(sql).fetchall()
    report = inspect_aggregate_population(sql, execute_probe=executor(database, []), cache={})
    assert report['data_modified'] is False
    assert 'complete-case population was requested' in report['warnings'][0]
    assert database.execute(sql).fetchall() == before


def test_evidenced_candidate_preserves_other_filters_grouping_rounding_and_output_non_null(database):
    sql = ('WITH q AS (SELECT person,x,y FROM scores WHERE x IS NOT NULL AND y IS NOT NULL AND active) '
           'SELECT person,ROUND(AVG(x),2) AS ax,ROUND(AVG(y),2) AS ay FROM q GROUP BY person ORDER BY person')
    quote = 'Compute the average x and average y independently.'
    result = independent_average_candidate(sql, decision='independent', evidence_quote=quote, documentation=quote,
                                          require_non_null_metrics=['x', 'y'])
    assert result['status'] == 'candidate'
    assert database.execute(result['sql']).fetchall() == [(1, 5.0, 7.0)]
    assert 'active' in result['sql'] and 'ROUND' in result['sql'] and 'ORDER BY' in result['sql']
    assert 'COUNT(x) > 0' in result['sql'] and 'COUNT(y) > 0' in result['sql']
    assert database.execute(sql).fetchall() == [(1, 8.0, 4.0)]


def test_no_evidence_or_complete_case_intent_keeps_original_sql():
    sql = 'SELECT AVG(x),AVG(y) FROM scores WHERE x IS NOT NULL AND y IS NOT NULL'
    assert independent_average_candidate(sql, decision='independent')['sql'] == sql
    assert independent_average_candidate(sql, decision='complete_case')['sql'] == sql


def test_shared_filtered_cte_cannot_be_changed_for_other_consumers():
    sql = ('WITH q AS (SELECT x,y FROM scores WHERE x IS NOT NULL AND y IS NOT NULL), '
           'a AS (SELECT AVG(x) AS x,AVG(y) AS y FROM q) SELECT * FROM a CROSS JOIN q')
    quote = 'Compute the averages independently.'
    result = independent_average_candidate(sql, decision='independent', evidence_quote=quote, documentation=quote)
    assert result['reason'] == 'shared_upstream_scope' and result['sql'] == sql


def test_only_explicitly_required_aggregate_outputs_gain_having_conditions(database):
    sql = 'SELECT AVG(x),AVG(y) FROM scores WHERE x IS NOT NULL AND active HAVING COUNT(*)>0'
    quote = 'Compute the averages independently.'
    result = independent_average_candidate(sql, decision='independent', evidence_quote=quote, documentation=quote,
                                          require_non_null_metrics=['x'])
    assert result['status'] == 'candidate' and 'COUNT(y)' not in result['sql']
    assert 'COUNT(*) > 0' in result['sql'] and 'COUNT(x) > 0' in result['sql']
    assert database.execute(result['sql']).fetchall() == [(5.0, 7.0)]


def test_missing_metric_groups_are_not_dropped_without_an_explicit_requirement(database):
    database.execute('INSERT INTO scores VALUES(3,NULL,9,true),(4,NULL,NULL,true)')
    sql = ('SELECT person,AVG(x),AVG(y) FROM scores WHERE x IS NOT NULL AND y IS NOT NULL AND active '
           'GROUP BY person ORDER BY person')
    quote = 'Report every person with their independent averages.'
    result = independent_average_candidate(sql, decision='independent', evidence_quote=quote, documentation=quote)
    assert result['status'] == 'candidate' and 'HAVING' not in result['sql']
    assert database.execute(result['sql']).fetchall() == [(1, 5.0, 7.0), (3, None, 9.0), (4, None, None)]
