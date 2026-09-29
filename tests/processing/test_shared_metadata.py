import copy
import json

from tableflow.processing.tools.observation_transport import _compact_cell_fact_defaults

def restore(item, defaults):
    result = copy.deepcopy(defaults)
    for key, value in item.items():
        result[key] = restore(value, result[key]) if isinstance(value, dict) and isinstance(result.get(key), dict) else copy.deepcopy(value)
    return result

def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)

def test_mixed_statuses_keep_explicit_exceptions_and_all_values():
    facts = [{'cell': f'A{i+1}', 'value': None, 'formula': None,
              'value_available': True, 'content_kind': 'blank',
              'storage': {'type': 'blank', 'raw_value_present': True}}
             for i in range(20)]
    facts[4].update(value=0, content_kind='number')
    facts[5].update(value=False, content_kind='boolean')
    facts[6].update(value='', content_kind='string')
    facts[7].update(formula='=A1', value_available=False, content_kind='formula')
    original = copy.deepcopy(facts)
    compacted, defaults = _compact_cell_fact_defaults(facts)
    assert 'value_available' not in defaults
    assert compacted[0]['value_available'] is True
    assert compacted[7]['value_available'] is False
    assert 'value' not in defaults and 'formula' not in defaults and 'cell' not in defaults
    assert encoded([restore(f, defaults) for f in compacted]) == encoded(facts)
    assert facts == original
    assert len(encoded(compacted)) + len(encoded(defaults)) < len(encoded(facts))

def test_missing_fields_do_not_inherit_invented_values():
    facts = [{'cell':f'A{i}', 'number_format':'General', 'value':None} for i in range(1,10)]
    facts[-1].pop('number_format')
    compacted, defaults = _compact_cell_fact_defaults(facts)
    assert 'number_format' not in defaults
    assert encoded([restore(f, defaults) for f in compacted]) == encoded(facts)

def test_typed_values_nested_fields_and_no_profitable_default():
    facts = [{'cell':f'A{i}', 'value':i, 'data_type':v, 'storage':{'type':v}}
             for i,v in enumerate([0, False, 0.0, 0, None, '0', 0])]
    compacted, defaults = _compact_cell_fact_defaults(facts)
    assert encoded([restore(f, defaults) for f in compacted]) == encoded(facts)
    assert _compact_cell_fact_defaults([{'cell':'A1','value':0}]) == ([{'cell':'A1','value':0}],{})
