import duckdb
import pytest

from tableflow.extraction.agents.interactive_sql_agent import InteractiveSQLAgent

DDL = 'CREATE TABLE customers(id INTEGER, name TEXT); CREATE TABLE orders(customer_id INTEGER, total INTEGER);'


@pytest.mark.parametrize('sql', [
    'SELECT c.name FROM customers c WHERE EXISTS(SELECT 1 FROM orders c WHERE c.total > 0)',
    'WITH customers AS (SELECT name AS label FROM customers) SELECT customers.label FROM customers',
    'SELECT c.* FROM customers c',
    'SELECT c.name FROM customers c WHERE EXISTS(SELECT 1 FROM orders o WHERE o.customer_id=c.id)',
    'SELECT c.name AS x FROM customers c UNION ALL SELECT c.total::TEXT AS x FROM orders c',
])
def test_executable_scope_shadowing_or_wildcard_is_not_blocked(sql):
    with duckdb.connect() as database:
        database.execute(DDL)
        database.execute(sql).fetchall()
    assert InteractiveSQLAgent._schema_binding_issues(sql, DDL) == []


def test_real_local_binding_error_is_still_rejected():
    issues = InteractiveSQLAgent._schema_binding_issues(
        'SELECT c.total FROM customers c WHERE EXISTS(SELECT 1 FROM orders c WHERE c.total > 0)', DDL)
    assert issues == ['column c.total is not present in the public schema for that alias']
