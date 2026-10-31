import copy

import pytest

from build_declared_public_ancestors import ancestor_closure


def manifest():
    return {'nodes': {
        'model.input': {'name': 'input', 'resource_type': 'model', 'raw_code': 'select * from raw',
                        'depends_on': {'nodes': ['source.raw']}},
        'model.output': {'name': 'output', 'resource_type': 'model', 'raw_code': 'select * from input',
                         'depends_on': {'nodes': ['model.input']}},
        'model.unrelated': {'name': 'unrelated', 'resource_type': 'model', 'raw_code': 'select current_date',
                            'depends_on': {'nodes': []}}},
        'sources': {'source.raw': {'name': 'raw', 'resource_type': 'source'}}}


def test_only_declared_ancestors_not_target_or_unrelated_clock_are_selected():
    original = manifest()
    before = copy.deepcopy(original)
    roots, closure = ancestor_closure(original, ['input'], {'output'})
    assert roots == ['model.input'] and closure == {'model.input', 'source.raw'}
    assert original == before


@pytest.mark.parametrize('fault', ['ambiguous', 'missing', 'target', 'clock', 'incomplete', 'unsupported'])
def test_unproven_closures_are_not_silently_executed(fault):
    data = manifest()
    refs = ['input']
    if fault == 'ambiguous':
        data['nodes']['model.package_input'] = copy.deepcopy(data['nodes']['model.input'])
    elif fault == 'missing':
        refs = ['missing']
    elif fault == 'target':
        refs = ['output']
    elif fault == 'clock':
        data['nodes']['model.input']['raw_code'] = 'select current_timestamp'
    elif fault == 'incomplete':
        data['sources'].clear()
    else:
        data['sources']['source.raw']['resource_type'] = 'snapshot'
    with pytest.raises(ValueError):
        ancestor_closure(data, refs, {'output'})
