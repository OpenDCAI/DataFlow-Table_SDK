"""Conservative public DBT-test adapter to generic caller output constraints."""

from collections.abc import Mapping


def _plain_test(item):
    if isinstance(item, str):
        return item, {}
    if not isinstance(item, Mapping) or len(item) != 1:
        return None, None
    name, options = next(iter(item.items()))
    if not isinstance(name, str) or not isinstance(options, Mapping):
        return None, None
    options = dict(options)
    config = options.pop('config', {})
    if not isinstance(config, Mapping):
        return None, None
    legacy = {key: options.pop(key) for key in ('severity', 'where', 'warn_if', 'error_if') if key in options}
    if any(key in config and config[key] != value for key, value in legacy.items()):
        return None, None
    config = {**config, **legacy}
    if set(config) - {'severity'} or str(config.get('severity', 'error')).lower() != 'error':
        return None, None
    arguments = options.pop('arguments', {})
    if not isinstance(arguments, Mapping) or set(arguments).intersection(options):
        return None, None
    return name, {**arguments, **options}


def derive_output_contract(model):
    """Do not infer rules from names, model answers, source samples or scores.

    Composite DBT uniqueness counts NULL groups. The generic API treats NULLs
    as distinct, so translate a composite key only with explicit NOT NULL on
    all its components. Unsupported/conditional tests remain observations.
    """
    if not isinstance(model, Mapping) or not isinstance(model.get('columns'), list):
        raise ValueError('Explicit public model columns required.')
    columns = model['columns']
    names = [row.get('name') for row in columns if isinstance(row, Mapping)]
    if (len(names) != len(columns) or not names or any(not isinstance(name, str) or not name.strip() for name in names)
            or len({name.casefold() for name in names}) != len(names)):
        raise ValueError('Unambiguous explicit output column names required.')
    contract = {'required_columns': names, 'not_null': [], 'unique': [], 'minimum_rows': 0,
                'case_sensitive_columns': False}
    evidence, unsupported = [], []
    for column in columns:
        for field in ('tests', 'data_tests'):
            tests = column.get(field, [])
            if not isinstance(tests, list):
                raise ValueError('Public tests must be a list.')
            for index, test in enumerate(tests):
                name, options = _plain_test(test)
                if name in {'not_null', 'unique'} and options == {}:
                    target = contract['not_null'] if name == 'not_null' else contract['unique']
                    value = column['name'] if name == 'not_null' else [column['name']]
                    if value not in target:
                        target.append(value)
                    evidence.append({'column': column['name'], 'field': field, 'index': index, 'rule': name})
                else:
                    unsupported.append({'column': column['name'], 'field': field, 'index': index,
                                        'reason': 'conditional_warning_custom_or_unsupported_test'})
    for field in ('tests', 'data_tests'):
        tests = model.get(field, [])
        if not isinstance(tests, list):
            raise ValueError('Model tests must be a list.')
        for index, test in enumerate(tests):
            name, options = _plain_test(test)
            key = options.get('combination_of_columns') if options is not None else None
            if (name == 'dbt_utils.unique_combination_of_columns' and set(options or {}) == {'combination_of_columns'}
                    and isinstance(key, list) and key and all(isinstance(item, str) and item in names for item in key)
                    and len(key) == len(set(key)) and set(key).issubset(contract['not_null'])):
                if key not in contract['unique']:
                    contract['unique'].append(key)
                evidence.append({'field': field, 'index': index, 'rule': name, 'columns': key})
            else:
                unsupported.append({'field': field, 'index': index,
                                    'reason': 'unsupported_or_not_provably_equivalent_null_semantics'})
    return {'output_contract': contract, 'evidence': evidence, 'unsupported': unsupported,
            'model_calls': 0, 'data_modified': False, 'enabled_in_live_generation': False,
            'semantics_caveats': ['Generic Python contracts and native SQL tests can differ for NaN and collation; validate the value domain before enforcement.'],
            'scope': 'Declared structural requirements only; passing is not semantic correctness. Never deduplicate/filter/fill to force a pass.'}
