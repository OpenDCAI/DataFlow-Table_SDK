"""Bounded observations of literal, documented row-level metric equations."""

from collections import defaultdict
from decimal import Decimal, InvalidOperation, localcontext
import json
from numbers import Number
import re


_NAME = r'[A-Za-z_][A-Za-z0-9_]*'
_DOC = re.compile(r'''^\s*\{\{\s*doc\(\s*['"](''' + _NAME + r''')['"]\s*\)\s*\}\}\s*$''')
_DIFFERENCE = re.compile(
    r'(?:^|(?<=[.!?])\s+)(?:This is the |The )difference of `(' + _NAME + r')` and `('
    + _NAME + r')`\.(?=\s|$)', re.I)


def documented_row_equations(documentation, *, maximum_rules=4):
    """Recognize one exact documentation form; do not infer formulas from names.

    Ambiguous, truncated or qualified definitions are not executable contracts.
    Both plain column metadata and the public model metadata envelope are
    supported. SQL proposals and project background never define equations.
    """
    if not isinstance(documentation, str) or len(documentation) > 200000 or maximum_rules <= 0:
        return []
    try:
        payload = json.loads(documentation)
    except (ValueError, TypeError, RecursionError):
        return []
    if not isinstance(payload, dict):
        return []
    contract = payload.get('public_model_contract', payload)
    if not isinstance(contract, dict) or not isinstance(contract.get('columns'), list):
        return []
    blocks = defaultdict(list)
    references = payload.get('referenced_documentation') or {}
    if isinstance(references, dict):
        for block in references.get('blocks') or []:
            if isinstance(block, dict) and isinstance(block.get('name'), str):
                blocks[block['name']].append(block)
    names, definitions = defaultdict(list), []
    for column in contract['columns']:
        if isinstance(column, dict) and isinstance(column.get('name'), str):
            names[column['name'].casefold()].append(column)
    for key, choices in names.items():
        if len(choices) != 1:
            continue
        column = choices[0]
        description = column.get('description')
        if not isinstance(description, str) or len(description) > 4000:
            continue
        reference = _DOC.fullmatch(description)
        provenance = {'column': column['name'], 'kind': 'literal_column_description'}
        if reference:
            alternatives = blocks.get(reference[1], [])
            texts = [block.get('description', block.get('text')) for block in alternatives]
            if (not alternatives or any(block.get('truncated') for block in alternatives)
                    or any(not isinstance(text, str) for text in texts) or len(set(texts)) != 1):
                continue
            description = texts[0]
            provenance = {'kind': 'referenced_literal_description', 'name': reference[1],
                          'sources': [{field: block[field] for field in ('path', 'sha256') if field in block}
                                      for block in alternatives]}
        # Conditional prose would need an actual semantic interpreter. Abstain
        # rather than treating one unconditional sentence as the complete rule.
        if len(description) > 4000 or re.search(r'\b(if|unless|except|otherwise|absolute)\b', description, re.I):
            continue
        matches = list(_DIFFERENCE.finditer(description))
        if len(matches) != 1:
            continue
        match = matches[0]
        operands = [name.casefold() for name in match.groups()]
        if (key in operands or len(set(operands)) != 2
                or any(len(names.get(name, [])) != 1 for name in operands)):
            continue
        definitions.append({'output': column['name'], 'operator': 'subtract',
                            'operands': [names[name][0]['name'] for name in operands],
                            'quote': match[0].strip(), 'provenance': provenance})
        if len(definitions) >= maximum_rules:
            break
    return definitions


def _number(value):
    if not isinstance(value, (Number, Decimal)) or isinstance(value, (bool, complex)):
        return None
    try:
        number = Decimal(str(value))
        return number if (number.is_finite() and len(number.as_tuple().digits) <= 128
                          and -128 <= number.adjusted() <= 128) else None
    except (InvalidOperation, TypeError, ValueError):
        return None


def inspect_documented_metrics(result, documentation, *, alias_renames=None, maximum_rows=10000):
    """Check returned rows only, never repair data or initiate model calls."""
    rules = documented_row_equations(documentation)
    if not rules or maximum_rows <= 0:
        return {}
    renames = alias_renames or {}
    columns = defaultdict(list)
    for name in result.columns:
        columns[str(renames.get(name, name)).casefold()].append(name)
    observations, warnings = [], []
    for rule in rules:
        fields = [rule['output'], *rule['operands']]
        if any(len(columns[name.casefold()]) != 1 for name in fields):
            continue
        frame = result.loc[:, [columns[name.casefold()][0] for name in fields]].iloc[:maximum_rows]
        checked, violations, unverified = 0, 0, 0
        with localcontext() as context:
            context.prec = 384
            for row in frame.itertuples(index=False, name=None):
                values = [_number(value) for value in row]
                if any(value is None for value in values):
                    unverified += 1
                    continue
                actual, left, right = values
                expected = left - right
                tolerance = Decimal('0.000001') + Decimal('0.00000001') * abs(expected)
                violations += int(abs(actual - expected) > tolerance)
                checked += 1
        observations.append({**rule, 'checked_rows': checked, 'violating_rows': violations,
                             'unverified_rows': unverified, 'returned_rows': len(result),
                             'uninspected_rows': max(0, len(result) - len(frame)),
                             'scope': 'returned_result_only', 'status': 'inconsistent' if violations else
                             'consistent_observed_rows' if checked else 'unverified'})
        if violations:
            warnings.append(f"Documented metric {fields[0]} = {fields[1]} - {fields[2]} is inconsistent in "
                            f'{violations}/{checked} checked returned rows. Verify the definitions, source measures '
                            'and aggregation grain; the observation does not identify which field is wrong. '
                            'Do not patch values or drop rows solely to satisfy the equation.')
    if not observations:
        return {}
    return {'mode': 'observe', 'documented_metric_equations': observations, 'warnings': warnings,
            'data_modified': False, 'additional_model_calls': 0}
