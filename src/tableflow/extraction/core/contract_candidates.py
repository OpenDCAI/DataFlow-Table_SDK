"""Small, citation-backed SQL alternatives derived from public requirements."""

from __future__ import annotations

import json
import re

import sqlglot
from sqlglot import exp


def requirement_texts(question: str, documentation: str) -> list[str]:
    texts = [question]
    try:
        payload = json.loads(documentation)
    except (ValueError, TypeError):
        texts.append(documentation)
    else:
        def visit(value, requirement=False):
            if isinstance(value, dict):
                for key, child in value.items():
                    label = str(key).lower()
                    # Reference code and SQL proposals do not establish business rules.
                    if any(token in label for token in ('sql', 'proposal', 'code', 'query')):
                        continue
                    visit(child, requirement or label in {
                        'description', 'requirements', 'requirement', 'rules', 'business_rules', 'instruction'})
            elif isinstance(value, list):
                for child in value:
                    visit(child, requirement)
            elif requirement and isinstance(value, str):
                texts.append(value)
        visit(payload)
    return list(dict.fromkeys(str(text).strip() for text in texts if text and len(str(text).strip()) >= 20))


def review_reasons(sql: str, *, dialect: str = 'duckdb') -> list[str]:
    try:
        tree = sqlglot.parse_one(sql, read=dialect)
    except sqlglot.errors.ParseError:
        return []
    if not isinstance(tree, exp.Query):
        return []
    reasons = []
    if tree.find(exp.Case):
        reasons.append('conditional_business_rules')
    if tree.find(exp.Window):
        reasons.append('window_grain_and_boundaries')
    if len(list(tree.find_all(exp.Join))) >= 2:
        reasons.append('multi_relationship_population')
    if tree.find(exp.Group) and tree.find(exp.AggFunc):
        reasons.append('aggregation_grain_and_measure')
    if any(len(list(where.find_all(exp.Predicate))) >= 2
           or any(len(values.expressions) >= 2 for values in where.find_all(exp.In))
           for where in tree.find_all(exp.Where)):
        reasons.append('compound_filter_population')
    return reasons


def _normalized(text):
    return re.sub(r'\s+', ' ', str(text)).strip().casefold()


def apply_documented_edits(sql: str, edits, requirements: list[str], *, dialect='duckdb'):
    """Apply a maximum of two uniquely located expression edits, or fail closed."""
    report = {'accepted': False, 'outcome': 'kept', 'edits': []}
    if not isinstance(edits, list) or not edits:
        return sql, report
    if len(edits) > 2:
        return sql, {**report, 'outcome': 'too_many_edits'}
    try:
        tree = sqlglot.parse_one(sql, read=dialect)
    except sqlglot.errors.ParseError:
        return sql, {**report, 'outcome': 'unparseable_original'}
    if not isinstance(tree, exp.Query):
        return sql, {**report, 'outcome': 'original_not_query'}
    output_names = tree.named_selects
    allowed = (exp.Binary, exp.Unary, exp.Case, exp.Func, exp.Column, exp.Alias, exp.Literal)
    for edit in edits:
        if not isinstance(edit, dict):
            return sql, {**report, 'outcome': 'invalid_edit'}
        quote = str(edit.get('requirement_quote') or '').strip()
        if not 20 <= len(quote) <= 500 or not any(_normalized(quote) in _normalized(text) for text in requirements):
            return sql, {**report, 'outcome': 'unsupported_requirement_quote'}
        try:
            originals = sqlglot.parse(str(edit.get('before') or ''), read=dialect)
            replacements = sqlglot.parse(str(edit.get('after') or ''), read=dialect)
        except sqlglot.errors.ParseError:
            return sql, {**report, 'outcome': 'unparseable_edit'}
        if (len(originals) != 1 or len(replacements) != 1 or not isinstance(originals[0], allowed)
                or not isinstance(replacements[0], allowed) or replacements[0].find(exp.Query)):
            return sql, {**report, 'outcome': 'unsupported_expression_scope'}
        old = originals[0]
        replacement = replacements[0]
        if isinstance(old, exp.Alias) and (
                not isinstance(replacement, exp.Alias) or replacement.alias != old.alias):
            return sql, {**report, 'outcome': 'output_alias_changed'}
        matches = [node for node in tree.walk() if node.sql(normalize=True, dialect=dialect)
                   == old.sql(normalize=True, dialect=dialect)]
        if len(matches) != 1:
            return sql, {**report, 'outcome': 'expression_not_uniquely_located'}
        matches[0].replace(replacement.copy())
        report['edits'].append({'before': old.sql(dialect=dialect), 'after': replacement.sql(dialect=dialect),
                                'requirement_quote': quote})
    if tree.named_selects != output_names:
        return sql, {**report, 'outcome': 'output_contract_changed'}
    result = tree.sql(dialect=dialect)
    if result == sqlglot.parse_one(sql, read=dialect).sql(dialect=dialect):
        return sql, {**report, 'outcome': 'unchanged'}
    return result, {**report, 'accepted': True, 'outcome': 'documented_expression_candidate'}
