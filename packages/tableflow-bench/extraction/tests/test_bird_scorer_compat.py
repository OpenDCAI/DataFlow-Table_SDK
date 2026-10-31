from pathlib import Path
import sys
from types import SimpleNamespace

import pytest
from sqlglot import parse_one

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / 'experiments/bird_interact'))
from oracle_scorer_compat import install, remove_plain_distinct
from validate_scorer_compat import saved_p1_candidates


@pytest.mark.parametrize('sql', [
    'SELECT DISTINCT ON (x) x, y FROM t ORDER BY x, y',
    'SELECT DISTINCT /* keep operator */ ON (x) x FROM t',
    'SELECT x FROM t WHERE x IS DISTINCT FROM y',
    'SELECT x FROM t WHERE x IS NOT DISTINCT FROM y',
    "SELECT ' DISTINCT ', 'DISTINCT ON (x)' AS label",
    'SELECT "DISTINCT" FROM t',
    "SELECT $$ DISTINCT $$ AS label",
])
def test_postgres_operators_and_literals_are_not_modified(sql):
    assert remove_plain_distinct([sql]) == [sql]


@pytest.mark.parametrize('sql, expected', [
    ('SELECT DISTINCT x FROM t', 'SELECT x FROM t'),
    ('SELECT COUNT(DISTINCT x) FROM t', 'SELECT COUNT(x) FROM t'),
    ('WITH x AS (SELECT DISTINCT y FROM t) SELECT DISTINCT ON (y) y FROM x ORDER BY y',
     'WITH x AS (SELECT y FROM t) SELECT DISTINCT ON (y) y FROM x ORDER BY y'),
])
def test_only_plain_distinct_is_removed_under_existing_comparator_policy(sql, expected):
    actual = remove_plain_distinct([sql])[0]
    assert parse_one(actual, read='postgres') == parse_one(expected, read='postgres')


def test_provided_connection_remains_authoritative_without_changing_sql():
    calls, rebindings = [], []
    marker = object()
    utils = SimpleNamespace(perform_query=lambda sql, db_name, conn=None:
                            calls.append((sql, db_name, conn)) or marker)
    db = SimpleNamespace()
    plan = install(db, utils, rebindings.append)
    connection = SimpleNamespace(info=SimpleNamespace(dbname='isolated__task'))
    assert utils.perform_query('SELECT COUNT(*) FROM t', 'missing_base', connection) is marker
    assert calls[-1] == ('SELECT COUNT(*) FROM t', 'isolated__task', connection)
    assert rebindings == [{'requested_database': 'missing_base', 'connection_database': 'isolated__task'}]
    assert utils.perform_query('SELECT 2', 'requested_base') is marker
    assert calls[-1] == ('SELECT 2', 'requested_base', None)
    assert not plan['reference_sql_changed']
    assert not plan['empty_result_policy_changed']
    assert not plan['custom_tests_changed']


def test_saved_regrade_uses_first_valid_outcome_and_p1_only():
    def entry(sql, attempt=1, error=None, phase=1):
        return {'arm': 'control52', 'task_id': 'a', 'attempt': attempt, 'record': {
            'task_id': 'a', 'error_class': error, 'phase1_passed': False, 'phase2_passed': False,
            'total_reward': 0,
            'actions': [{'action': 'submit_sql', 'phase': phase, 'arguments': {'sql': sql},
                         'response': {'passed': False}}]}}
    original = 'SELECT DISTINCT ON (x) x FROM t ORDER BY x'
    records = [entry('SELECT 1', error='infra_failure'), entry(original, attempt=2),
               entry(original + ' DESC', attempt=3)]
    selected = saved_p1_candidates(records, ['a'])
    assert len(selected) == 1 and selected[0]['sql'] == original
    assert selected[0]['source_attempt'] == 2
    assert saved_p1_candidates([entry(original, phase=2)], ['a']) == []
    assert saved_p1_candidates([entry(original, error='infra_failure')], ['a']) == []
