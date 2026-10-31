"""Relational input preparation must preserve semantics and fail explicitly."""

from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import duckdb
import pytest

from tableflow.extraction.core.logical_inputs import prepare_logical_inputs, inline_logical_inputs
from tableflow.extraction.core.native_engine import execute_native_sql


@pytest.fixture(autouse=True)
def offline():
    with patch('requests.sessions.Session.request', side_effect=AssertionError('No model calls allowed')):
        yield


@pytest.fixture
def sources(tmp_path):
    users = tmp_path / 'users.csv'
    users.write_text('id,name\n1,Ada\n2,Bo\n3,Cal\n')
    orders = tmp_path / 'orders.csv'
    orders.write_text('person_id,amount\n1,10\n1,10\n2,\n')
    return [{'type': 'csv', 'connection_config': {'file_path': str(path), 'table_name': name}}
            for path, name in ((users, 'users'), (orders, 'orders'))]


def run(sources, tmp_path, definitions, roots=('customers',), **options):
    return prepare_logical_inputs(sources, definitions, list(roots), cache_directory=tmp_path / 'cache', **options)


def rows(prepared):
    file = prepared['preferred_datasources'][0]['connection_config']['file_path']
    with duckdb.connect() as db:
        return db.execute('SELECT * FROM read_parquet(?)', [file]).fetchall()


def test_existing_membership_not_broadened_and_callers_data_unchanged(sources, tmp_path):
    original = deepcopy(sources)
    result = run(sources, tmp_path, [
        {'name': 'customers', 'sql': 'SELECT u.id,u.name FROM users u WHERE EXISTS '
         '(SELECT 1 FROM orders o WHERE o.person_id=u.id) ORDER BY u.id'}])
    assert result['status'] == 'prepared', result.get('reason')
    assert rows(result) == [(1, 'Ada'), (2, 'Bo')]
    assert result['original_datasources'] == original == sources
    assert result['model_calls'] == 0
    assert result['evidence'][0]['roundtrip_mismatches'] == 0


@pytest.mark.parametrize('join,expected', [('SEMI', [(1, 'Ada'), (2, 'Bo')]), ('ANTI', [(3, 'Cal')])])
def test_membership_only_rhs_remains_a_preparation_dependency(sources, tmp_path, join, expected):
    definitions = [{'name': 'paid', 'sql': 'SELECT person_id FROM orders'},
                   {'name': 'customers', 'sql': 'SELECT u.* FROM users u ' + join +
                    ' JOIN paid p ON p.person_id=u.id ORDER BY u.id'}]
    result = run(sources, tmp_path, definitions)
    assert result['status'] == 'prepared', result.get('reason')
    assert rows(result) == expected
    assert result['evidence'][0]['source_aliases'] == ['orders', 'users']
    portable = inline_logical_inputs('SELECT u.name FROM users u ' + join +
        ' JOIN paid p ON p.person_id=u.id ORDER BY u.id', definitions)
    assert execute_native_sql(sources, portable).name.tolist() == [row[1] for row in expected]


def test_nested_views_cte_shadowing_duplicates_and_nulls(sources, tmp_path):
    result = run(sources, tmp_path, [
        {'name': 'purchases', 'sql': 'SELECT * FROM orders'},
        {'name': 'customers', 'sql': 'WITH local AS (SELECT * FROM purchases) '
         'SELECT u.id,o.amount FROM users u JOIN local o ON o.person_id=u.id ORDER BY u.id'}])
    assert result['status'] == 'prepared', result.get('reason')
    assert rows(result) == [(1, 10.0), (1, 10.0), (2, None)]
    assert result['evidence'][0]['rows'] == 3


@pytest.mark.parametrize('definitions', [
    [{'name': 'customers', 'sql': 'SELECT * FROM missing'}],
    [{'name': 'customers', 'sql': 'SELECT * FROM other'}, {'name': 'other', 'sql': 'SELECT * FROM customers'}],
    [{'name': 'customers', 'sql': 'SELECT * FROM users'}, {'name': 'customers', 'sql': 'SELECT * FROM orders'}],
    [{'name': 'users', 'sql': 'SELECT 1'}, {'name': 'customers', 'sql': 'SELECT * FROM users'}],
])
def test_bad_graph_returns_all_original_inputs_not_a_partial_selection(sources, tmp_path, definitions):
    result = run(sources, tmp_path, definitions)
    assert result['status'] == 'unsupported'
    assert result['preferred_datasources'] == sources
    assert result['reason']
    assert not list((tmp_path / 'cache').glob('*.parquet'))


@pytest.mark.parametrize('sql', [
    'DELETE FROM users', 'SELECT * FROM users; DROP TABLE users',
    "SELECT * FROM read_csv('/any/other/file.csv')", 'SELECT * FROM sqlite_scan(\'other.db\',\'users\')',
    "SELECT * FROM 'https://example.invalid/secret.parquet'",
])
def test_supplied_queries_cannot_mutate_or_read_unlisted_data(sources, tmp_path, sql):
    result = run(sources, tmp_path, [{'name': 'customers', 'sql': sql}])
    assert result['status'] == 'unsupported'
    assert result['preferred_datasources'] == sources


def test_a_second_failed_root_never_leaves_a_partially_prepared_selection(sources, tmp_path):
    cache = tmp_path / 'cache'
    cache.mkdir()
    preserved = cache / 'user_owned.txt'
    preserved.write_text('keep')
    result = run(sources, tmp_path, [
        {'name': 'customers', 'sql': 'SELECT id FROM users'},
        {'name': 'broken', 'sql': 'SELECT nonexistent_column FROM users'}], roots=('customers', 'broken'))
    assert result['status'] == 'unsupported'
    assert result['preferred_datasources'] == sources
    assert preserved.read_text() == 'keep'
    assert not list(cache.glob('*.parquet'))


def test_local_files_remain_denied_even_inside_scalar_subqueries(sources, tmp_path):
    secret = tmp_path / 'unrelated.txt'
    secret.write_text('must not be read')
    escaped = str(secret).replace("'", "''")
    result = run(sources, tmp_path, [{'name': 'customers',
        'sql': "SELECT (SELECT content FROM read_text('" + escaped + "')) FROM users"}])
    assert result['status'] == 'unsupported'


def test_decimal_values_survive_the_actual_native_loader(sources, tmp_path):
    result = run(sources, tmp_path, [{'name': 'customers',
        'sql': "SELECT id,1.20::DECIMAL(8,2) AS amount FROM users ORDER BY id"}])
    assert result['status'] == 'prepared', result.get('reason')
    assert result['evidence'][0]['roundtrip_mismatches'] == 0
    assert result['evidence'][0]['native_loader_mismatches'] == 0


def test_unused_bad_definitions_do_not_break_valid_requested_inputs(sources, tmp_path):
    result = run(sources, tmp_path, [{'name': 'customers', 'sql': 'SELECT * FROM users'},
                                    {'name': 'unused', 'sql': 'not sql'}])
    assert result['status'] == 'prepared', result.get('reason')
    direct = run(sources, tmp_path, [], roots=('users',))
    assert direct['preferred_datasources'] == [sources[0]]
    assert direct['evidence'] == []


def test_constant_reference_inputs_do_not_require_an_unrelated_source_load(sources, tmp_path):
    from tableflow.extraction.core.logical_inputs import load_native_tables
    def loader(specs):
        assert all(spec['type'] == 'parquet' for spec in specs), 'Only the generated cache should be loaded.'
        return load_native_tables(specs)
    with patch('tableflow.extraction.core.logical_inputs.load_native_tables', side_effect=loader):
        result = run(sources, tmp_path, [{'name': 'customers', 'sql': 'SELECT 1 AS id'}])
    assert result['status'] == 'prepared', result.get('reason')
    assert rows(result) == [(1,)]


def test_nested_definition_limit_and_timer_failure_preserve_original_inputs(sources, tmp_path):
    definitions = [{'name': 'customers', 'sql': 'SELECT * FROM another'},
                   {'name': 'another', 'sql': 'SELECT * FROM users'}]
    result = run(sources, tmp_path, definitions, maximum_definitions=1)
    assert result['status'] == 'unsupported'
    assert result['preferred_datasources'] == sources
    with patch('tableflow.extraction.core.logical_inputs.time.monotonic', side_effect=[0, 100, 101]):
        result = run(sources, tmp_path, definitions, timeout_seconds=1)
    assert result['error_type'] == 'TimeoutError'
    assert not list((tmp_path / 'cache').glob('*.parquet'))


@pytest.mark.parametrize('query', [
    'SELECT customers.id,customers.name FROM customers ORDER BY id DESC LIMIT 1',
    'SELECT c.id,c.name FROM customers c ORDER BY id DESC LIMIT 1',
    'SELECT main.customers.id,main.customers.name FROM main.customers ORDER BY id DESC LIMIT 1',
    'WITH local AS (SELECT * FROM customers) SELECT id,name FROM local ORDER BY id DESC LIMIT 1',
])
def test_inline_preserves_aliases_output_order_and_limit(sources, tmp_path, query):
    definitions = [{'name': 'customers', 'sql': 'SELECT u.id,u.name FROM users u WHERE EXISTS '
                    '(SELECT 1 FROM orders o WHERE o.person_id=u.id)'}]
    prepared = run(sources, tmp_path, definitions)
    assert prepared['status'] == 'prepared', prepared.get('reason')
    logical = execute_native_sql(prepared['preferred_datasources'], query)
    compiled = execute_native_sql(sources, inline_logical_inputs(query, definitions))
    assert compiled.to_dict('records') == logical.to_dict('records') == [{'id': 2, 'name': 'Bo'}]


def test_inline_local_cte_shadowing_does_not_change_an_upstream_definition(sources, tmp_path):
    definitions = [{'name': 'purchases', 'sql': 'SELECT * FROM orders'},
                   {'name': 'customers', 'sql': 'SELECT u.id,u.name FROM users u JOIN purchases p ON p.person_id=u.id'}]
    query = 'WITH purchases AS (SELECT 99 AS unrelated) SELECT id,name FROM customers ORDER BY id'
    compiled = execute_native_sql(sources, inline_logical_inputs(query, definitions))
    assert compiled.to_dict('records') == [{'id': 1, 'name': 'Ada'}, {'id': 1, 'name': 'Ada'}, {'id': 2, 'name': 'Bo'}]


def test_inline_does_not_expand_shadowed_or_unreferenced_definitions(sources):
    definitions = [{'name': 'customers', 'sql': 'not sql'}]
    query = 'WITH customers AS (SELECT 1 AS id) SELECT * FROM customers'
    assert execute_native_sql(sources, inline_logical_inputs(query, definitions)).to_dict('records') == [{'id': 1}]
    cyclic = [{'name': 'customers', 'sql': 'SELECT * FROM customers'}]
    with pytest.raises(ValueError, match='Cyclic'):
        inline_logical_inputs('SELECT * FROM customers', cyclic)


@pytest.mark.parametrize('expression', ['random()', 'CURRENT_TIMESTAMP', 'CURRENT_DATE'])
def test_volatile_input_values_cannot_be_cached_then_recomputed_as_equivalent(sources, tmp_path, expression):
    definitions = [{'name': 'customers', 'sql': 'SELECT id,' + expression + ' AS value FROM users'}]
    result = run(sources, tmp_path, definitions)
    assert result['status'] == 'unsupported'
    assert result['preferred_datasources'] == sources
    with pytest.raises(ValueError, match='Volatile'):
        inline_logical_inputs('SELECT * FROM customers', definitions)


def test_nan_and_null_cannot_be_silently_conflated_by_a_dataframe_loader(sources, tmp_path):
    definitions = [{'name': 'customers', 'sql': "SELECT id,CASE WHEN id=1 THEN 'nan'::DOUBLE "
                    "WHEN id=2 THEN NULL ELSE 2.0 END AS value FROM users"}]
    result = run(sources, tmp_path, definitions)
    if result['status'] == 'prepared':
        query = 'SELECT id,isnan(value) AS nan,value IS NULL AS empty FROM customers ORDER BY id'
        assert execute_native_sql(result['preferred_datasources'], query).equals(
            execute_native_sql(sources, inline_logical_inputs(query, definitions)))
    else:
        assert 'Native loader roundtrip' in result['reason']
        assert result['preferred_datasources'] == sources
        assert not list((tmp_path / 'cache').glob('*.parquet'))
