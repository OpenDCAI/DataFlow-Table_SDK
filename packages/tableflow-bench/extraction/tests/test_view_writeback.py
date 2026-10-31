import duckdb
import pandas as pd
import pytest

from tableflow.extraction.core.view_writeback import protect_view_writeback


def catalog(connection):
    return {'views': [{'schema': schema, 'name': name, 'sql': sql} for schema, name, sql in
                     connection.execute('select schema_name,view_name,sql from duckdb_views() where not internal').fetchall()],
            'relations': connection.execute('select table_schema,table_name from information_schema.tables').fetchall(),
            'catalog': connection.execute('select current_database()').fetchone()[0]}


def test_same_view_writeback_preserves_duplicates_nulls_and_live_clock():
    with duckdb.connect() as db:
        db.execute('create table raw_data as select * from (values (1, NULL), (1, NULL), (2, 3)) t(id,amount)')
        db.execute('create view report as select *, current_date as evaluated_on from raw_data')
        sql = 'select id, amount, evaluated_on from main.report where id >= 1'
        expected = db.execute(sql).fetchdf()
        repair = protect_view_writeback(sql, target_names=['report'], **catalog(db))
        assert repair['status'] == 'rewritten' and repair['model_calls'] == 0
        assert repair['data_values_frozen'] is False and 'CURRENT_DATE' in repair['sql']
        assert 'FROM main.report' not in repair['sql']
        db.execute('create or replace view report as ' + repair['sql'])
        pd.testing.assert_frame_equal(db.execute('select * from report').fetchdf(), expected)


def test_indirect_path_is_expanded_without_capturing_a_shadowed_cte():
    with duckdb.connect() as db:
        db.execute('create table source as select 4 as id')
        db.execute('create view report as select id from source')
        db.execute('create view dependent as select id * 2 as id from report')
        sql = 'with report as (select 99 as id) select d.id, r.id as local_id from dependent d cross join report r'
        expected = db.execute(sql).fetchdf()
        repair = protect_view_writeback(sql, target_names=['report'], **catalog(db))
        assert {row['name'] for row in repair['expanded_views']} == {'report', 'dependent'}
        db.execute('create or replace view report as ' + repair['sql'])
        pd.testing.assert_frame_equal(db.execute('select * from report').fetchdf(), expected)


def test_unrelated_view_and_cte_reference_are_not_replaced():
    with duckdb.connect() as db:
        db.execute('create table source as select 4 as id')
        db.execute('create view report as select id from source')
        sql = 'with report as (select 99 as id) select id from report'
        repair = protect_view_writeback(sql, target_names=['report'], **catalog(db))
        assert repair['status'] == 'unchanged' and repair['sql'] == sql
        assert protect_view_writeback('select * from report', target_names=['another'], **catalog(db))['status'] == 'unchanged'


def test_inlined_view_physical_sources_cannot_be_captured_by_outer_ctes():
    with duckdb.connect() as db:
        db.execute('create table source as select 4 as id')
        db.execute('create view report as select id from source')
        sql = 'with source as (select 99 as id) select * from main.report'
        expected = db.execute(sql).fetchdf()
        repair = protect_view_writeback(sql, target_names=['report'], **catalog(db))
        assert repair['status'] == 'rewritten'
        db.execute('create or replace view report as ' + repair['sql'])
        pd.testing.assert_frame_equal(db.execute('select * from report').fetchdf(), expected)
        assert expected['id'].tolist() == [4]


@pytest.mark.parametrize('body,reason', [
    ('select * from report', 'cyclic'),
    ("select * from read_csv_auto('/private/data.csv')", 'dynamic'),
    ('select * from other.main.base', 'local_catalog'),
    ('select random() from base', 'volatile'),
    ('select unknown_function(id) from base', 'unverified'),
])
def test_unsafe_or_unverifiable_definitions_are_not_written(body, reason):
    result = protect_view_writeback('select * from main.report', target_names=['report'], catalog='memory',
        relations=[('main', 'report'), ('main', 'base')],
        views=[{'schema': 'main', 'name': 'report', 'sql': 'create view report as ' + body}])
    assert result['status'] == 'unsupported' and result['sql'] is None
    assert reason in result['reason']


def test_column_alias_lists_and_ambiguous_names_remain_explicitly_unsupported():
    metadata = {'schema': 'main', 'name': 'report', 'sql': 'create view report(x) as select id from base'}
    result = protect_view_writeback('select * from main.report', target_names=['report'], catalog='memory',
        relations=[('main', 'report'), ('main', 'base')], views=[metadata])
    assert result['status'] == 'unsupported' and 'alias_list' in result['reason']
    result = protect_view_writeback('select * from main.report', target_names=['report'], catalog='memory',
        relations=[('main', 'report'), ('main', 'base')], views=[metadata, metadata])
    assert result['status'] == 'unsupported' and 'ambiguous' in result['reason']


def test_no_silent_expansion_beyond_declared_budgets():
    with duckdb.connect() as db:
        db.execute('create table source as select 4 as id')
        db.execute('create view report as select id from source')
        db.execute('create view dependent as select id from report')
        metadata = catalog(db)
        result = protect_view_writeback('select * from dependent', target_names=['report'], maximum_views=1, **metadata)
        assert result['status'] == 'unsupported'
        result = protect_view_writeback('select * from dependent', target_names=['report'], maximum_characters=10, **metadata)
        assert result['status'] == 'unsupported'
