import pytest

from public_output_test_contract import derive_output_contract


def test_simple_constraints_keep_explicit_provenance_and_allow_empty_result():
    report = derive_output_contract({'columns': [{'name': 'id', 'tests': ['not_null', 'unique']}, {'name': 'label'}]})
    assert report['output_contract'] == {'required_columns': ['id', 'label'], 'not_null': ['id'],
        'unique': [['id']], 'minimum_rows': 0, 'case_sensitive_columns': False}
    assert len(report['evidence']) == 2
    assert not report['enabled_in_live_generation']


@pytest.mark.parametrize('test', [
    {'unique': {'severity': 'warn'}}, {'unique': {'config': {'where': 'active'}}},
    {'not_null': {'error_if': '> 10'}}, {'unique': {'config': {'enabled': False}}},
    {'my_custom_test': {}}, {'unique': {'column_name': 'different_column'}},
    {'unique': {'config': {'severity': 'warn'}, 'severity': 'error'}},
])
def test_soft_conditional_or_custom_tests_are_not_hardened(test):
    report = derive_output_contract({'columns': [{'name': 'id', 'tests': [test]}]})
    assert not report['output_contract']['not_null']
    assert not report['output_contract']['unique']
    assert report['unsupported']


def test_composite_nullable_key_does_not_silently_change_null_semantics():
    model = {'columns': [{'name': 'a'}, {'name': 'b'}],
             'tests': [{'dbt_utils.unique_combination_of_columns': {'combination_of_columns': ['a', 'b']}}]}
    assert derive_output_contract(model)['output_contract']['unique'] == []
    for column in model['columns']:
        column['data_tests'] = ['not_null']
    assert derive_output_contract(model)['output_contract']['unique'] == [['a', 'b']]


def test_no_constraint_inferred_from_column_name_or_description():
    report = derive_output_contract({'columns': [{'name': 'customer_id', 'description': 'Unique customer ID'}]})
    assert not report['output_contract']['not_null'] and not report['output_contract']['unique']


def test_ambiguous_column_interface_is_refused():
    with pytest.raises(ValueError):
        derive_output_contract({'columns': [{'name': 'ID'}, {'name': 'id'}]})
