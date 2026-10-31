import pytest

from tableflow.extraction.core.output_contract import declared_projection_columns


@pytest.mark.parametrize('sql,expected', [
    ('select id, name from customers', ['id', 'name']),
    ('select count(*) as total from customers', ['total']),
    ('select x as "Display Name" from customers', ['Display Name']),
    ('with x as (select * from customers) select id from x', ['id']),
    ('with x as (select id, name as label from customers) select * from x', ['id', 'label']),
    ('with x as (select id from customers), y as (select * from x) select y.* from y', ['id']),
    ("select id, trim(name) as label from {{ ref('customers') }}", ['id', 'label']),
    ("select id from {{ source('app', 'users') }}", ['id']),
    ('select id from a union all select customer_id from b', ['id']),
])
def test_only_explicit_projection_names_become_interface(sql, expected):
    assert declared_projection_columns(sql) == expected


@pytest.mark.parametrize('sql', [
    'select * from customers', 'select customers.* from customers',
    'select id, ID from customers', 'select id + 1 from customers',
    "select * from {{ var('table') }}", 'select {{ arbitrary_macro() }} as id',
    'create table x as select id from customers', 'select id from customers; select name from customers',
    '{% for x in columns %}select x{% endfor %}', None, '',
    'with x as (select * from customers) select * from x',
    'with x as (select id, name from customers) select * exclude(name) from x',
    'with x as (select id from customers) select * from x join customers using(id)',
    'with x(renamed_id) as (select id from customers) select * from x',
    'select id from a union all by name select customer_id from b',
    pytest.param('select ' + 'x' * 100001, id='oversized'),
])
def test_ambiguous_shapes_are_not_invented(sql):
    assert declared_projection_columns(sql) == []
