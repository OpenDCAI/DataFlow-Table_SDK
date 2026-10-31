import pytest

from replay_declared_plan_inputs import compare_recorded_schema


def item(dtype, rows=2, column='name'):
    return {'items': {'rows': rows, 'columns': [(column, dtype)]}}


def test_only_verified_varchar_dtype_display_drift_is_accepted():
    differences = compare_recorded_schema(item('str'), item('object'), {('items', 'name'): 'VARCHAR'})
    assert len(differences) == 1 and differences[0]['verified_sql_type'] == 'VARCHAR'
    assert not compare_recorded_schema(item('int32'), item('int32'), {})


@pytest.mark.parametrize('new,old,types', [
    (item('str'), item('object'), {}),
    (item('str'), item('object'), {('items', 'name'): 'INTEGER'}),
    (item('float64'), item('int64'), {}),
    (item('str', rows=1), item('object'), {('items', 'name'): 'VARCHAR'}),
    (item('str', column='different'), item('object'), {('items', 'name'): 'VARCHAR'}),
])
def test_unknown_or_semantic_schema_change_still_refuses_replay(new, old, types):
    with pytest.raises(ValueError):
        compare_recorded_schema(new, old, types)
