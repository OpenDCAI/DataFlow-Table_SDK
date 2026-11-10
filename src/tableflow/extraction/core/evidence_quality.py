"""Bounded, local evidence for source dependencies and candidate joins."""

from __future__ import annotations

from collections import Counter, defaultdict
import math
import numbers
import re
from typing import Any, Iterable


def name_tokens(value: str) -> set[str]:
    value = re.sub(r'([a-z])([A-Z])', r'\1 \2', value)
    words = re.findall(r'[^\W_]+', value.lower())
    return {word[:-3] + 'y' if word.endswith('ies') else
            word[:-1] if len(word) > 3 and word.endswith('s') and not word.endswith(('ss', 'us')) else word
            for word in words}


def join_name_prior(left_table: str, left_column: str, right_table: str, right_column: str,
                    *, left_unique: bool, right_unique: bool, has_alternative: bool = False) -> int:
    def references(column: str, target: str) -> bool:
        tokens = name_tokens(column)
        if not tokens & {'id', 'key', 'identifier', 'code'}:
            return False
        entity = tokens - {'id', 'key', 'identifier', 'code'}
        target_tokens = name_tokens(target) - {'data', 'table', 'record'}
        return bool(entity and target_tokens and entity <= target_tokens)
    # A naming convention is a tie-breaker, not a declared FK constraint.
    prior = int(right_unique and references(left_column, right_table)) + int(
        left_unique and references(right_column, left_table))
    if prior or not has_alternative:
        return prior
    different_entities = not (name_tokens(left_table) & name_tokens(right_table))
    own_identifier = references(left_column, left_table) or references(right_column, right_table)
    return -1 if different_entities and own_identifier else 0


def named_query_dependencies(question: str, schemas: dict[int, dict], required: Iterable[str]) -> list[dict]:
    # Literals are values, not references to similarly named tables/columns.
    text = re.sub(r'''"[^"]*"|(?<!\w)'[^']*'(?!\w)|`[^`]*`''', '', question)
    words = name_tokens(text)
    output_words = set().union(*(name_tokens(str(name)) for name in required))
    providers: dict[str, set[int]] = defaultdict(set)
    for index, schema in schemas.items():
        table = name_tokens(str(schema['table']))
        if table and table <= words and table - {'data', 'table', 'record'}:
            providers['table:' + ' '.join(sorted(table))].add(index)
        for column in schema['columns']:
            tokens = name_tokens(str(column))
            if re.fullmatch(r'(?:k|c|col_?|field_?|extra_?)\d+', str(column), re.I):
                continue
            if len(tokens) > 1:
                tokens -= {'id', 'key', 'code', 'count', 'name', 'detail', 'value'}
            if tokens and tokens <= words and not tokens <= output_words:
                providers['column:' + ' '.join(sorted(tokens))].add(index)
    return [{'label': label, 'providers': sorted(indices)} for label, indices in sorted(providers.items())]


def _raw_key(value: Any) -> str:
    if isinstance(value, numbers.Integral) and not isinstance(value, bool):
        return f'n:{int(value)}'
    if isinstance(value, numbers.Real) and not isinstance(value, bool):
        number = float(value)
        if math.isfinite(number) and number.is_integer():
            return f'n:{int(number)}'
    return f's:{value}'


def sample_key_profile(series, limit: int) -> dict:
    sample = series.iloc[:max(1, limit)].dropna()
    raw = Counter(_raw_key(value) for value in sample)
    normalized = Counter()
    originals: dict[str, set[str]] = defaultdict(set)
    prefixes = set()
    for value in sample:
        match = re.fullmatch(r'([A-Za-z_][A-Za-z_ -]*|)(\d+)', str(value).strip())
        if isinstance(value, numbers.Integral) and not isinstance(value, bool):
            match = re.fullmatch(r'()(\d+)', str(int(value))) if value >= 0 else None
        elif isinstance(value, numbers.Real) and not isinstance(value, bool):
            number = float(value)
            match = re.fullmatch(r'()(\d+)', str(int(number))) if math.isfinite(number) and number.is_integer() and number >= 0 else None
        if match:
            prefix, digits = match.groups()
            key = str(int(digits))
            normalized[key] += 1
            originals[key].add(_raw_key(value))
            prefixes.add(prefix)
    return {
        'raw': raw, 'normalized': normalized,
        'normalization_collision': any(len(values) > 1 for values in originals.values()),
        'mixed_prefixes': len(prefixes) > 1,
        'complete': len(series) <= limit,
    }


def join_sample_evidence(left: dict, right: dict, *, key_like: bool) -> dict:
    left_counts, right_counts = left['raw'], right['raw']
    raw_overlap = left_counts.keys() & right_counts.keys()
    normalized_overlap = left['normalized'].keys() & right['normalized'].keys() if key_like else set()
    normalization_safe = not any(profile['normalization_collision'] or profile['mixed_prefixes']
                                 for profile in (left, right))
    comparison = 'raw'
    if not raw_overlap and normalized_overlap and normalization_safe:
        left_counts, right_counts = left['normalized'], right['normalized']
        comparison = 'normalized_candidate'
    overlap = left_counts.keys() & right_counts.keys()
    # Unparseable IDs remain unmatched rows, not invisible denominator entries.
    left_n, right_n = sum(left['raw'].values()), sum(right['raw'].values())
    left_matched = sum(left_counts[key] for key in overlap)
    right_matched = sum(right_counts[key] for key in overlap)
    pairs = sum(left_counts[key] * right_counts[key] for key in overlap)
    return {
        'raw_overlap': len(raw_overlap), 'normalized_overlap': len(normalized_overlap),
        'normalization_ambiguous': bool(normalized_overlap and not normalization_safe),
        'coverage': {
            'left': round(left_matched / left_n, 3) if left_n else 0.0,
            'right': round(right_matched / right_n, 3) if right_n else 0.0,
            'left_unique': bool(left_n and len(left_counts) == left_n),
            'right_unique': bool(right_n and len(right_counts) == right_n),
            'left_fanout': round(pairs / left_matched, 3) if left_matched else 0.0,
            'right_fanout': round(pairs / right_matched, 3) if right_matched else 0.0,
            'complete': left['complete'] and right['complete'], 'comparison': comparison,
            'left_complete': left['complete'], 'right_complete': right['complete'],
        },
    }


def join_structure_bonus(coverage: dict) -> float:
    # Partial samples cannot establish full uniqueness or FK coverage.
    weight = 1.0 if coverage['complete'] else 0.35
    if coverage['left_unique'] and not coverage['right_unique']:
        parent_weight = 1.0 if coverage.get('left_complete', coverage['complete']) else 0.35
        return parent_weight * 0.3 * coverage['right']
    if coverage['right_unique'] and not coverage['left_unique']:
        parent_weight = 1.0 if coverage.get('right_complete', coverage['complete']) else 0.35
        return parent_weight * 0.3 * coverage['left']
    if coverage['left_unique'] and coverage['right_unique']:
        return weight * 0.3 * min(coverage['left'], coverage['right'])
    return -0.15 if max(coverage['left_fanout'], coverage['right_fanout']) > 2 else 0.0


def normalized_key_expression(table: str, column: str, profile: dict, *, dialect: str = 'duckdb') -> str | None:
    if dialect != 'duckdb' or profile['normalization_collision'] or profile['mixed_prefixes']:
        return None
    keys = profile['normalized']
    if not keys or max(map(len, keys)) > 38:
        return None
    quote = lambda name: '"' + str(name).replace('"', '""') + '"'
    value = f'CAST({quote(table)}.{quote(column)} AS VARCHAR)'
    # Match the same prefix-and-digits domain as sample_key_profile. Integral
    # float representations and leading zeros must compare like their integers.
    digits = (f"regexp_extract({value}, "
              "'^(?:[A-Za-z_][A-Za-z_ -]*)?([0-9]+)(?:[.]0+)?$', 1)")
    return f'TRY_CAST({digits} AS DECIMAL(38,0))'
