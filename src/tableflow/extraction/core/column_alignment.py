"""Bounded column-name hypotheses from corroborated public record matches."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from collections import Counter
from itertools import combinations
import re

import pandas as pd

from .evidence_quality import name_tokens


OPAQUE_COLUMN = re.compile(r'(?:k\d+|c\d+|col(?:umn)?[_-]?\d+|field[_-]?\d+|extra[_-]?\d+)$', re.I)


def _number(value):
    text = str(value).strip()
    try:
        result = Decimal(text)
    except InvalidOperation:
        match = re.fullmatch(r'[A-Za-z_][A-Za-z_ -]*([0-9]+(?:[.]0+)?)', text)
        if not match:
            return None
        result = Decimal(match.group(1))
    return result if result.is_finite() else None


def _anchors(frame):
    result = {}
    for column in frame.columns:
        values = frame[column].dropna().astype(str)
        if len(values) < 3 or not values.is_unique or values.str.len().mean() < 3:
            continue
        if all(_number(value) is not None for value in values):
            continue
        result[str(column)] = {str(value): pos for pos, value in enumerate(frame[column]) if not pd.isna(value)}
    return result


def _text_affix(left, right):
    """A fixed decoration can corroborate names, never authorize a JOIN."""
    if any(_number(value) is not None for value in [*left, *right]):
        return None
    if len(set(left)) < 3 or len(set(right)) < 3:
        return None
    for short, long, direction in ((left, right, 'right'), (right, left, 'left')):
        if not short[0] or len(short[0]) < 3 or long[0].count(short[0]) != 1:
            continue
        position = long[0].find(short[0])
        if position < 0:
            continue
        prefix, suffix = long[0][:position], long[0][position + len(short[0]):]
        if not prefix + suffix or len(prefix + suffix) > 64:
            continue
        if all(b == prefix + a + suffix for a, b in zip(short, long)):
            return direction, prefix, suffix
    return None


def _affix_record_pairs(left, right):
    """Find one-to-one, nearly complete text decorations without row-order assumptions."""
    output = []
    for short, long, reverse in ((left, right, False), (right, left, True)):
        first = next(iter(short))
        if len(first) < 3 or _number(first) is not None:
            continue
        for example in long:
            if example.count(first) != 1:
                continue
            position = example.find(first)
            prefix, suffix = example[:position], example[position + len(first):]
            if not prefix + suffix or len(prefix + suffix) > 64:
                continue
            matches = [(value, prefix + value + suffix) for value in short if prefix + value + suffix in long]
            if (len(matches) < 3 or len(matches) / len(short) < .8 or len(matches) / len(long) < .8):
                continue
            pairs = [(short[a], long[b]) for a, b in matches]
            if reverse:
                pairs = [(b, a) for a, b in pairs]
            if pairs not in output:
                output.append(pairs)
    return output[0] if len(output) == 1 else []


def _comparison(left, right):
    if any(pd.isna(value) for value in [*left, *right]):
        return None
    if len({str(value) for value in left}) < 3:
        return None
    if all(str(a) == str(b) for a, b in zip(left, right)):
        return 'equal_on_aligned_records'
    if _text_affix(list(map(str, left)), list(map(str, right))):
        return 'uniform_text_affix_on_aligned_records'
    lnum, rnum = [_number(value) for value in left], [_number(value) for value in right]
    if any(value is None for value in [*lnum, *rnum]):
        return None
    if len(set(lnum)) < 3:
        return None
    if len({b - a for a, b in zip(lnum, rnum)}) == 1:
        return 'constant_numeric_difference_on_aligned_records'
    return None


def _validated_numeric_anchors(left, right):
    """Numeric equality alone is not record identity; require other attributes."""
    def unique_numeric(frame):
        result = {}
        for column in frame.columns:
            values = [_number(value) if not pd.isna(value) else None for value in frame[column]]
            if len(values) < 5 or any(value is None for value in values) or len(set(values)) != len(values):
                continue
            result[column] = {value: pos for pos, value in enumerate(values)}
        return result

    output = []
    for lcol, lvalues in unique_numeric(left).items():
        for rcol, rvalues in unique_numeric(right).items():
            shared = sorted(lvalues.keys() & rvalues.keys())
            if len(shared) < 5 or len(shared) / min(len(lvalues), len(rvalues)) < .8:
                continue
            pairs = [(lvalues[value], rvalues[value]) for value in shared]
            matches = []
            for a in left.columns:
                if a == lcol:
                    continue
                lseries = left[a].iloc[[i for i, _ in pairs]].tolist()
                for b in right.columns:
                    if b == rcol:
                        continue
                    rseries = right[b].iloc[[j for _, j in pairs]].tolist()
                    comparison = _comparison(lseries, rseries)
                    if comparison:
                        matches.append((comparison != 'equal_on_aligned_records', str(a), str(b)))
            # Independent columns must corroborate the pairing. Duplicate counters
            # cannot count as several confirmations of the same pattern.
            used_left, used_right, signatures = set(), set(), set()
            for _, a, b in sorted(matches):
                values = left[a].iloc[[i for i, _ in pairs]].tolist()
                numeric = [_number(value) for value in values]
                signature = tuple(value - numeric[0] for value in numeric) if all(
                    value is not None for value in numeric) else tuple(map(str, values))
                if a in used_left or b in used_right or signature in signatures:
                    continue
                used_left.add(a)
                used_right.add(b)
                signatures.add(signature)
            if len(signatures) >= 3:
                output.append((str(lcol), str(rcol), pairs))
    return output


def _categorical_label_hypotheses(frames: dict, question: str, row_counts: dict) -> list[dict]:
    """Equal complete value bags suggest labels, never per-record identity."""
    words = name_tokens(question)
    bags = {}
    for table, frame in frames.items():
        if len(frame) != row_counts.get(table) or not 5 <= len(frame) <= 128:
            continue
        for column in frame.columns:
            values = frame[column]
            if values.isna().any():
                continue
            text = values.astype(str).tolist()
            counts = Counter(text)
            if not 3 <= len(counts) < len(text) or any(_number(value) is not None for value in text):
                continue
            bags[(table, str(column))] = counts
    output = []
    for (table, column), bag in bags.items():
        if not OPAQUE_COLUMN.fullmatch(column):
            continue
        for (other_table, other_column), other_bag in bags.items():
            if (table == other_table or OPAQUE_COLUMN.fullmatch(other_column)
                    or not name_tokens(other_column) & words or bag != other_bag):
                continue
            output.append({'table': table, 'physical_column': column, 'candidate_label': other_column,
                'label_source_table': other_table, 'aligned_records': 0,
                'comparison': 'equal_complete_categorical_multiset',
                'record_anchor': {'basis': 'distribution_only_no_record_identity'},
                'sample_pairs': [], 'scope': 'Tentative categorical label only. Equal complete value '
                'multisets do not identify individual records, keys, authoritative sources or value conversions.'})
    return output


def aligned_column_hypotheses(frames: dict, question: str, *, limit: int = 8,
                              row_counts: dict | None = None) -> list[dict]:
    if not any(OPAQUE_COLUMN.fullmatch(str(column)) for frame in frames.values() for column in frame.columns):
        return []
    sampled = {name: frame.iloc[:128] for name, frame in frames.items()}
    anchors = {name: _anchors(frame) for name, frame in sampled.items()}
    hypotheses = {}
    for left_name, right_name in combinations(sorted(sampled), 2):
        left, right = sampled[left_name], sampled[right_name]
        alignments = []
        for lanchor, lvalues in anchors[left_name].items():
            for ranchor, rvalues in anchors[right_name].items():
                shared = sorted(lvalues.keys() & rvalues.keys())
                if len(shared) >= 3 and len(shared) / min(len(lvalues), len(rvalues)) >= .8:
                    alignments.append((lanchor, ranchor, [(lvalues[value], rvalues[value]) for value in shared]))
                else:
                    pairs = _affix_record_pairs(lvalues, rvalues)
                    if pairs:
                        alignments.append((lanchor, ranchor, pairs))
        alignments.extend(_validated_numeric_anchors(left, right))
        for lanchor, ranchor, pairs in alignments:
                for source, target, stable, ttable, anchor, other_anchor, positions in (
                    (left, right, left_name, right_name, lanchor, ranchor, pairs),
                    (right, left, right_name, left_name, ranchor, lanchor, [(b, a) for a, b in pairs]),
                ):
                    source_values = {col: source[col].iloc[[a for a, _ in positions]].tolist()
                                     for col in source.columns if OPAQUE_COLUMN.fullmatch(str(col))}
                    target_values = {col: target[col].iloc[[b for _, b in positions]].tolist()
                                     for col in target.columns if not OPAQUE_COLUMN.fullmatch(str(col))}
                    for physical in source.columns:
                        if not OPAQUE_COLUMN.fullmatch(str(physical)):
                            continue
                        lseries = source_values[physical]
                        for candidate in target.columns:
                            if OPAQUE_COLUMN.fullmatch(str(candidate)):
                                continue
                            rseries = target_values[candidate]
                            comparison = _comparison(lseries, rseries)
                            if comparison is None:
                                continue
                            key = (stable, str(physical), str(candidate))
                            item = {'table': stable, 'physical_column': str(physical),
                                'candidate_label': str(candidate), 'label_source_table': ttable,
                                'aligned_records': len(positions), 'comparison': comparison,
                                'record_anchor': {'column': anchor, 'other_column': other_anchor,
                                    'basis': ('unique_or_uniformly_decorated_text' if lanchor in anchors[left_name] and ranchor in anchors[right_name]
                                              else 'numeric_equality_corroborated_by_three_attribute_patterns')},
                                'sample_pairs': [[str(a), str(b)] for a, b in zip(lseries[:2], rseries[:2])],
                                'scope': 'Name hypothesis only. No value conversion or source authority is established.'}
                            if key not in hypotheses or len(positions) > hypotheses[key]['aligned_records']:
                                hypotheses[key] = item
    if row_counts is not None:
        for item in _categorical_label_hypotheses(sampled, question, row_counts):
            key = (item['table'], item['physical_column'], item['candidate_label'])
            hypotheses.setdefault(key, item)
    labels = {}
    for table, physical, candidate in hypotheses:
        labels.setdefault((table, physical), set()).add(candidate)
    hypotheses = {key: value for key, value in hypotheses.items() if len(labels[key[:2]]) == 1}
    words = name_tokens(question)
    tables = set().union(*(name_tokens(table) for table in sampled)) if sampled else set()
    def priority(item):
        tokens = name_tokens(item['candidate_label'])
        related_key = bool(tokens & {'id', 'key', 'identifier'} and (tokens - {'id', 'key', 'identifier'}) & tables)
        return (-len(tokens & words), -int(related_key), -item['aligned_records'],
                item['table'], item['physical_column'], item['candidate_label'])
    return sorted(hypotheses.values(), key=priority)[:max(0, limit)]
