"""Execution-only datasource selection must preserve SQL and complete results."""

from unittest.mock import patch

import pandas as pd
import pytest
import duckdb

from tableflow.extraction.core import native_engine


def sources(tmp_path):
    frames = {'customers': pd.DataFrame({'id': [1, 2, 3], 'name': ['Ada', 'Bo', None]}),
              'orders': pd.DataFrame({'id': [1, 1, 2], 'amount': [10, 10, 3]}),
              'unrelated': pd.DataFrame({'id': [0], 'payload': ['unused']})}
    specs = []
    for name, frame in frames.items():
        file = tmp_path / (name + '.parquet')
        with duckdb.connect() as connection:
            connection.register('fixture', frame)
            connection.execute('COPY fixture TO ? (FORMAT PARQUET)', [str(file)])
        specs.append({'name': name, 'type': 'parquet',
                      'connection_config': {'file_path': str(file), 'table_name': name}})
    return specs


@pytest.mark.parametrize('sql,loaded', [
    ('SELECT name FROM customers ORDER BY id', ['customers']),
    ('SELECT c.name, o.amount FROM customers c JOIN orders o ON c.id=o.id ORDER BY c.id', ['customers', 'orders']),
    ('SELECT c.name FROM customers c SEMI JOIN orders o ON c.id=o.id ORDER BY c.id', ['customers', 'orders']),
    ('SELECT c.name FROM customers c ANTI JOIN orders o ON c.id=o.id ORDER BY c.id', ['customers', 'orders']),
    ('WITH orders AS (SELECT * FROM unrelated) SELECT c.name FROM customers c ANTI JOIN orders o ON c.id=o.id ORDER BY c.id', ['customers', 'unrelated']),
    ('WITH chosen AS (SELECT id FROM orders WHERE amount>5) SELECT c.name FROM customers c SEMI JOIN chosen o ON c.id=o.id ORDER BY c.id', ['customers', 'orders']),
    ('SELECT c.name FROM customers c WHERE EXISTS (SELECT 1 FROM orders o WHERE o.id=c.id) ORDER BY c.id', ['customers', 'orders']),
    ('WITH unrelated AS (SELECT * FROM customers) SELECT name FROM unrelated ORDER BY id', ['customers']),
    ('SELECT name FROM main.customers WHERE id IN (SELECT id FROM orders)', ['customers', 'orders']),
    ('SELECT "name" FROM "CUSTOMERS" ORDER BY id', ['customers']),
    ('SELECT 1 AS constant', []),
])
def test_results_match_full_loading_including_duplicates_nulls_and_cte_shadowing(tmp_path, sql, loaded):
    specs = sources(tmp_path)
    expected = native_engine._execute_duckdb_query(native_engine.load_native_tables(specs), sql)
    with patch.object(native_engine, '_load_table_dataframe', wraps=native_engine._load_table_dataframe) as loader:
        actual = native_engine.execute_native_sql(specs, sql)
    pd.testing.assert_frame_equal(actual, expected)
    assert [call.args[0]['name'] for call in loader.call_args_list] == loaded


@pytest.mark.parametrize('join', ['LEFT SEMI', 'RIGHT SEMI', 'RIGHT ANTI'])
def test_unsupported_duckdb_join_spellings_keep_original_parser_error(tmp_path, join):
    specs = sources(tmp_path)
    sql = f'SELECT c.id FROM customers c {join} JOIN orders o ON c.id=o.id'
    assert native_engine._execution_datasources(specs, sql) == specs[:2]
    with pytest.raises(duckdb.ParserException) as full:
        native_engine._execute_duckdb_query(native_engine.load_native_tables(specs), sql)
    with pytest.raises(duckdb.ParserException) as selected:
        native_engine.execute_native_sql(specs, sql)
    assert str(selected.value) == str(full.value)


@pytest.mark.parametrize('sql', [
    'SHOW TABLES', 'SELECT * FROM duckdb_tables()', 'SELECT * FROM query_table(\'customers\')',
    'SELECT * FROM information_schema.tables', 'SELECT * FROM unknown_source',
    'SELECT * FROM customers; SELECT * FROM orders', 'not valid SQL',
    'SELECT c.* FROM customers c SEMI JOIN unknown_source o ON c.id=o.id',
    "SELECT c.* FROM customers c ANTI JOIN query_table('orders') o ON c.id=o.id",
    'SELECT c.* FROM customers c SEMI JOIN information_schema.tables t ON c.name=t.table_name',
])
def test_uncertain_scope_preserves_full_original_datasources(tmp_path, sql):
    specs = sources(tmp_path)
    assert native_engine._execution_datasources(specs, sql) is specs


def test_implicit_sqlite_table_discovery_is_not_guessed(tmp_path):
    specs = sources(tmp_path) + [{'type': 'sqlite', 'connection_config': {'database_path': 'unknown.sqlite'}}]
    assert native_engine._execution_datasources(specs, 'SELECT * FROM customers') is specs


def test_casefold_collisions_keep_original_registration_order(tmp_path):
    specs = sources(tmp_path)
    duplicate = {**specs[0], 'name': 'CUSTOMERS',
                 'connection_config': {**specs[0]['connection_config'], 'table_name': 'CUSTOMERS'}}
    both = [specs[0], duplicate, specs[2]]
    assert native_engine._execution_datasources(both, 'SELECT * FROM customers') == both[:2]
