import json

import duckdb
import pytest

from audit_public_test_observations import declared_checks, observe


def test_column_rules_are_explicit_not_guessed_from_names():
    checks, skipped = declared_checks({'columns': [{'name': 'id', 'tests': ['unique', 'not_null']},
                                                 {'name': 'other_id'}]})
    assert [check['kind'] for check in checks] == ['unique', 'not_null']
    assert all(check['columns'] == ['id'] for check in checks)
    assert not skipped


def test_conditional_custom_disabled_and_conflicting_rules_are_not_enforced():
    contract = {'columns': [
        {'name': 'a', 'tests': [{'unique': {'config': {'where': 'active'}}}]},
        {'name': 'b', 'tests': [{'unique': {'config': {'enabled': False}}}]},
        {'name': 'c', 'tests': ['custom.unique']},
        {'name': 'd', 'tests': ['unique'], 'data_tests': ['not_null']}]}
    checks, skipped = declared_checks(contract)
    assert not checks and len(skipped) == 4


@pytest.mark.parametrize('nested', [True, False])
def test_composite_keys_support_documented_old_and_new_argument_shapes(nested):
    arguments = {'combination_of_columns': ['id', 'kind']}
    check, skipped = declared_checks({'data_tests': [{'dbt_utils.unique_combination_of_columns':
        {'arguments': arguments} if nested else arguments}]})
    assert check == [{'kind': 'unique_combination', 'columns': ['id', 'kind'], 'null_semantics': 'group_null'}]
    assert not skipped


def test_real_duckdb_null_semantics_differ_for_single_and_composite_uniqueness():
    contract = {'tests': [{'dbt_utils.unique_combination_of_columns': {'combination_of_columns': ['id', 'kind']}}],
                'columns': [{'name': 'id', 'tests': ['unique', 'not_null']}]}
    checks, _ = declared_checks(contract)
    with duckdb.connect() as db:
        db.execute('CREATE TABLE answer(id INTEGER, kind VARCHAR)')
        db.execute("INSERT INTO answer VALUES(1,'a'),(1,'a'),(NULL,NULL),(NULL,NULL)")
        report = observe(db, 'main', 'answer', checks)
        assert db.execute('SELECT COUNT(*) FROM answer').fetchone()[0] == 4
    values = {check['kind']: check['violating_rows'] for check in report['checks']}
    assert values == {'unique_combination': 4, 'unique': 2, 'not_null': 2}
    assert all(check['status'] == 'violated' for check in report['checks'])
    assert '"a"' not in json.dumps(report)


def test_missing_columns_are_not_scored_as_a_success_or_filled():
    with duckdb.connect() as db:
        db.execute('CREATE TABLE answer(id INTEGER)')
        report = observe(db, 'main', 'answer', [{'kind': 'not_null', 'columns': ['missing']}])
    assert report['checks'][0]['status'] == 'missing_or_ambiguous_columns'


def test_name_quoting_does_not_turn_public_column_names_into_executable_sql():
    with duckdb.connect() as db:
        name = 'x"; DROP TABLE answer;--'
        db.execute('CREATE TABLE answer("' + name.replace('"', '""') + '" INTEGER)')
        report = observe(db, 'main', 'answer', [{'kind': 'not_null', 'columns': [name]}])
        assert report['checks'][0]['status'] == 'passed'
        assert db.execute('SELECT COUNT(*) FROM answer').fetchone()[0] == 0


def test_query_budget_does_not_silently_certify_unobserved_checks():
    with duckdb.connect() as db:
        db.execute('CREATE TABLE answer(id INTEGER)')
        checks = [{'kind': 'not_null', 'columns': ['id']}, {'kind': 'unique', 'columns': ['id']}]
        report = observe(db, 'main', 'answer', checks, maximum_checks=1)
    assert len(report['checks']) == 1 and report['unobserved_checks'] == 1
