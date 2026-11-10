"""Validate explicit caller output constraints without changing SQL or data."""

from collections import Counter
from collections.abc import Mapping
from decimal import Decimal
import hashlib
import json

import numpy as np
import pandas as pd


def declared_projection_columns(sql):
    """Recover a caller's explicit output interface, not its query semantics.

    Unknown templates, physical wildcards, implicit expression names and
    duplicate names fail closed. A sole wildcard over one local CTE may inherit
    its explicit projection. DBT placeholders are parsed, never executed.
    """
    import re
    import sqlglot
    from sqlglot import exp
    from sqlglot.optimizer.scope import Scope, build_scope

    if not isinstance(sql, str) or not sql.strip() or len(sql) > 100000:
        return []
    template = re.compile(r'''\{\{\s*(?:ref|source)\s*\(\s*['"][^'"]+['"]\s*(?:,\s*['"][^'"]+['"]\s*)?\)\s*\}\}''')
    literal = template.sub('"__caller_public_relation__"', sql)
    if any(marker in literal for marker in ('{{', '{%', '{#')):
        return []
    try:
        statements = sqlglot.parse(literal, read='duckdb')
    except sqlglot.errors.SqlglotError:
        return []
    if len(statements) != 1 or not isinstance(statements[0], exp.Query):
        return []
    def columns(scope, seen):
        if scope is None or id(scope) in seen or len(seen) >= 16 or scope.outer_columns:
            return []
        seen = {*seen, id(scope)}
        if isinstance(scope.expression, exp.SetOperation):
            if scope.expression.args.get('by_name'):
                return []
            children = getattr(scope, 'set_operation_scopes', None)
            if children is None:
                children = getattr(scope, 'union_scopes', None)
            if not isinstance(children, (list, tuple)) or len(children) < 2:
                return []
            shapes = [columns(child, seen) for child in children]
            return shapes[0] if shapes and all(shape and len(shape) == len(shapes[0]) for shape in shapes) else []
        if not isinstance(scope.expression, exp.Select):
            return []
        selected = scope.expression.selects
        if len(selected) == 1 and selected[0].is_star:
            if len(scope.selected_sources) != 1:
                return []
            alias, (_, source) = next(iter(scope.selected_sources.items()))
            qualifier = selected[0].table if isinstance(selected[0], exp.Column) else ''
            if not isinstance(source, Scope) or qualifier and qualifier.casefold() != alias.casefold():
                return []
            # EXCLUDE/REPLACE/RENAME change the interface and need their own
            # interpreter; do not silently inherit the unmodified CTE shape.
            star = selected[0].this if isinstance(selected[0], exp.Column) else selected[0]
            return [] if any(star.args.values()) else columns(source, seen)
        names = []
        for column in selected:
            if isinstance(column, exp.Alias):
                name = column.alias
            elif isinstance(column, exp.Column) and not column.is_star:
                name = column.name
            else:
                return []
            if not name.strip() or len(name) > 128:
                return []
            names.append(name)
        return names if names and len({name.casefold() for name in names}) == len(names) else []

    try:
        return columns(build_scope(statements[0]), set())
    except (ValueError, sqlglot.errors.SqlglotError):
        return []


def column_name_key(name, *, case_sensitive=True):
    """SQL-style ASCII identifier folding, never Unicode/value normalization."""
    return name if case_sensitive else name.translate(str.maketrans(
        'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'))


def normalize_output_contract(contract):
    allowed = {'required_columns', 'not_null', 'unique', 'minimum_rows', 'case_sensitive_columns'}
    if not isinstance(contract, Mapping) or set(contract) - allowed:
        raise ValueError('Output contract contains unsupported fields.')
    case_sensitive = contract.get('case_sensitive_columns', True)
    if type(case_sensitive) is not bool:
        raise ValueError('case_sensitive_columns must be a boolean.')

    def names(value):
        if (not isinstance(value, (list, tuple)) or any(not isinstance(name, str) or not name.strip() for name in value)
                or len(value) != len(set(value))
                or not case_sensitive and len(value) != len({column_name_key(name, case_sensitive=False) for name in value})):
            raise ValueError('Output contract columns must be distinct nonempty strings.')
        return list(value)

    unique = contract.get('unique', [])
    if not isinstance(unique, (list, tuple)):
        raise ValueError('Unique constraints must be lists of column-name lists.')
    groups = [names(group) for group in unique]
    if any(not group for group in groups):
        raise ValueError('Unique constraints cannot have an empty key.')
    minimum = contract.get('minimum_rows', 0)
    if type(minimum) is not int or minimum < 0:
        raise ValueError('minimum_rows must be a nonnegative integer.')
    normalized = {'required_columns': names(contract.get('required_columns', [])),
                  'not_null': names(contract.get('not_null', [])), 'unique': groups, 'minimum_rows': minimum}
    if 'case_sensitive_columns' in contract:
        normalized['case_sensitive_columns'] = case_sensitive
    return normalized


def _null(value):
    flag = pd.isna(value)
    return isinstance(flag, (bool, np.bool_)) and bool(flag)


def output_contract_documentation(documentation, contract):
    """Keep caller documentation while making active constraints visible up front."""
    if not any((contract['required_columns'], contract['not_null'], contract['unique'], contract['minimum_rows'])):
        return documentation
    try:
        payload = json.loads(documentation or '{}')
    except (TypeError, ValueError):
        payload = None
    if not isinstance(payload, dict):
        payload = {'description': str(documentation or '')}
    if 'explicit_caller_output_contract' in payload and payload['explicit_caller_output_contract'] != contract:
        raise ValueError('Conflicting explicit caller output contracts.')
    payload['explicit_caller_output_contract'] = contract
    payload['output_contract_scope'] = ('Caller-declared result constraints. Preserve requested populations and source '
        'semantics; do not blindly filter rows, deduplicate, fill NULLs or weaken a contract to pass validation. '
        'Report genuine conflicts with the source data.')
    return json.dumps(payload, ensure_ascii=False)


def _key(value):
    if isinstance(value, (bool, np.bool_)):
        return ('boolean', bool(value))
    if isinstance(value, (int, float, np.integer, np.floating, Decimal)):
        return ('number', Decimal(str(value)))
    hash(value)
    return (type(value).__name__, value)


def validate_output_contract(query_result, contract):
    """Check full results only. Passing constraints never certifies business logic.

    Unique keys use NULL-distinct semantics: rows with a missing key
    component are excluded; use not_null as well for a mandatory entity key.
    Python NaN/pandas missing sentinels count as missing public result values;
    this is not a replacement for database-specific NaN or collation semantics.
    Column-name matching is exact unless the caller explicitly opts into
    ASCII case-insensitive identifiers. That option never folds data values or
    renames output columns; case-ambiguous result schemas remain unverified.
    Counts contain no source-row values. Unsupported values are unverified,
    never silently stringified, sampled, filtered or classified as a pass.
    """
    contract = normalize_output_contract(contract)
    report = {'status': 'unverified', 'violations': [], 'unverified': [],
        'contract_sha256': hashlib.sha256(json.dumps(contract, sort_keys=True).encode()).hexdigest(),
        'scope': 'Explicit caller output constraints only; passing is NOT proof of business correctness.',
        'data_modified': False, 'model_calls': 0}
    if not any((contract['required_columns'], contract['not_null'], contract['unique'], contract['minimum_rows'])):
        return {**report, 'status': 'not_applicable'}
    if not isinstance(query_result, Mapping):
        return {**report, 'unverified': ['No structured query result.']}
    columns, rows, count = (query_result.get(key) for key in ('columns', 'data', 'row_count'))
    if (not isinstance(columns, (list, tuple)) or any(not isinstance(name, str) for name in columns)
            or len(columns) != len(set(columns))):
        return {**report, 'unverified': ['Missing or ambiguous output column names.']}
    case_sensitive = contract.get('case_sensitive_columns', True)
    if not case_sensitive and len(columns) != len({column_name_key(name, case_sensitive=False) for name in columns}):
        return {**report, 'unverified': ['Case-ambiguous output column names.']}
    if (not isinstance(rows, (list, tuple)) or type(count) is not int or count < 0 or len(rows) != count
            or any(not isinstance(row, Mapping) or set(columns) - set(row) for row in rows)):
        return {**report, 'unverified': ['Full, schema-consistent result rows are required; previews cannot be certified.']}
    report['rows_checked'] = count
    requested = list(dict.fromkeys([*contract['required_columns'], *contract['not_null'],
                                   *(name for group in contract['unique'] for name in group)]))
    actual = {column_name_key(name, case_sensitive=case_sensitive): name for name in columns}
    matched = {name: actual.get(column_name_key(name, case_sensitive=case_sensitive)) for name in requested}
    missing = [name for name in requested if matched[name] is None]
    if missing:
        report['violations'].append({'kind': 'missing_columns', 'columns': missing})
    if count < contract['minimum_rows']:
        report['violations'].append({'kind': 'minimum_rows', 'minimum': contract['minimum_rows'], 'actual': count})
    for name in contract['not_null']:
        if name in missing:
            continue
        try:
            nulls = sum(_null(row[matched[name]]) for row in rows)
        except (TypeError, ValueError, ArithmeticError):
            report['unverified'].append({'kind': 'not_null', 'columns': [name], 'reason': 'Unsupported values.'})
            continue
        if nulls:
            report['violations'].append({'kind': 'not_null', 'columns': [name], 'violating_rows': nulls})
    for group in contract['unique']:
        if any(name in missing for name in group):
            continue
        try:
            counts = Counter(tuple(_key(row[matched[name]]) for name in group) for row in rows
                             if not any(_null(row[matched[name]]) for name in group))
        except (TypeError, ValueError, ArithmeticError):
            report['unverified'].append({'kind': 'unique', 'columns': group, 'reason': 'Unsupported key values.'})
            continue
        duplicates = [n for n in counts.values() if n > 1]
        if duplicates:
            report['violations'].append({'kind': 'unique', 'columns': group,
                                         'violating_rows': sum(duplicates), 'duplicate_groups': len(duplicates)})
    report['status'] = 'violated' if report['violations'] else 'unverified' if report['unverified'] else 'passed'
    return report


def output_contract_feedback(report):
    details = json.dumps({'status': report['status'], 'violations': report['violations'][:8],
        'unverified': report['unverified'][:4]}, ensure_ascii=False)
    return ('Explicit output contract was not verified: ' + details[:1800]
            + '. Repair the source/query logic within the existing request budget. Do not blindly drop rows, '
              'apply DISTINCT, fill NULLs, or weaken the contract. Report conflicts with source data or '
              'requested population instead. These checks do not certify business correctness.')


def output_contract_repair_evidence(result, *, maximum_sql_characters=12000):
    """Preserve the rejected executed candidate, not rows or a fabricated fix."""
    if type(maximum_sql_characters) is not int or not 1 <= maximum_sql_characters <= 32000:
        raise ValueError('A bounded SQL evidence limit is required.')
    report = result.get('output_contract_validation') or {}
    sql = result.get('last_sql')
    if (result.get('success') is not False or report.get('status') not in {'violated', 'unverified'}
            or not isinstance(sql, str) or not sql.strip()):
        return None
    complete = len(sql) <= maximum_sql_characters
    evidence = {'status': 'rejected_output_contract',
        'candidate_sql_sha256': hashlib.sha256(sql.encode('utf-8')).hexdigest(),
        'candidate_sql_characters': len(sql), 'candidate_sql_included': complete,
        'validation': {key: report[key] for key in ('status', 'violations', 'unverified', 'contract_sha256') if key in report},
        'model_calls': 0, 'data_modified': False, 'accepted_for_delivery': False,
        'instruction': 'This is the executed but rejected candidate in the module input namespace, not accepted SQL. '
            'Use the declared requirements and source evidence to repair within the remaining shared budget. '
            'Do not blindly deduplicate, filter rows, fill NULLs or weaken the contract. '
            'If candidate SQL is omitted, retrieve the full recorded candidate; a partial SQL prefix is not supplied.'}
    if complete:
        evidence['candidate_sql'] = sql
    return evidence
