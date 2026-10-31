import pytest

from audit_target_projection_reuse import projection_source


@pytest.mark.parametrize('sql', [
    'select id,name from cost', 'select c.id as event_id,c.name from main.cost c order by c.id',
    'select * from cost', 'select c.* from cost c',
])
def test_direct_projection_patterns_are_observed(sql):
    assert projection_source(sql) == 'cost'


@pytest.mark.parametrize('sql', [
    'select distinct id from cost', 'select * from cost where id>1',
    'select * from cost limit 1', 'select * from cost offset 1',
    'select cast(id as int) from cost', 'select count(*) from cost',
    'select * from cost join events using(id)', 'with x as(select * from cost) select * from x',
    'select * exclude(name) from cost', 'select * replace(id+1 as id) from cost',
    "select * from query_table('cost')", 'select 1', 'select * from cost; select * from cost',
])
def test_transformations_filters_and_unsupported_scopes_are_not_identity_claims(sql):
    assert projection_source(sql) is None
