"""Reversible presentation of already observed, typed formula matrices.

No workbook access, inference of missing formulas, or execution.
The caller must supply formula identities from a typed reader, not from '=' text.
Use the same Excel-relative Translator as the existing workbook profile/reader.
"""
from __future__ import annotations

import copy
import json
import math
import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Callable

from openpyxl.formula import Tokenizer
from openpyxl.formula.tokenizer import TokenizerError
from openpyxl.formula.translate import Translator, TranslatorError
from openpyxl.utils.cell import get_column_letter, range_boundaries


ENCODING = 'formula_runs_v1'
RULE = ('Spans describe existing formulas by Excel relative translation from the first cell; '
        'other_cells are exact overrides (null is blank), not errors. No edit is implied.')
_A1 = r'\$?[A-Z]{1,3}\$?[1-9][0-9]*'
_REFERENCE = re.compile(r"(?:(?:'(?:[^']|'')+'|[\w.]+)!)?" + _A1 + r'(?::' + _A1 + r')?\Z')


def serialize(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


def byte_size(value):
    return len(serialize(value).encode('utf-8'))


@dataclass(frozen=True)
class Projection:
    payload: dict
    reason: str
    spans: int = 0
    represented_formulas: int = 0
    exact_overrides: int = 0


def _bounds(payload):
    if payload.get('encoding') != 'worksheet_matrix_v1' or payload.get('view') != 'formulas':
        raise ValueError('not a formula matrix')
    if any(k in payload for k in ('rows', 'rule')):
        raise ValueError('reserved projection keys')
    bounds = range_boundaries(payload['address'])
    c1, r1, c2, r2 = bounds
    if not all(type(x) is int for x in bounds) or not (1 <= c1 <= c2 <= 16384 and 1 <= r1 <= r2 <= 1048576):
        raise ValueError('invalid rectangle')
    if r2-r1 >= 50 or c2-c1 >= 20:
        raise ValueError('outside existing bounded matrix window')
    matrix = payload['values']
    if not isinstance(matrix, list) or len(matrix) != r2-r1+1:
        raise ValueError('invalid matrix height')
    for row in matrix:
        if not isinstance(row, list) or len(row) != c2-c1+1:
            raise ValueError('invalid matrix width')
        for value in row:
            if value is not None and type(value) not in (str, bool, int, float):
                raise ValueError('non-scalar facts retain original representation')
            if type(value) is float and not math.isfinite(value):
                raise ValueError('non-finite scalar')
    expected_axes = {'rows': list(range(r1, r2+1)),
                     'columns': [get_column_letter(c) for c in range(c1, c2+1)]}
    if payload.get('axes') != expected_axes:
        raise ValueError('coordinate axes disagree')
    return bounds


def supported_formula(formula, origin):
    """Deliberately narrow: ordinary A1 formulas only; never guess named syntax.

    Tables, external/3D refs, arrays, spill/implicit intersection, named ranges,
    shared placeholders and dynamic reference construction remain literal.
    Exact text round-trip below is an additional gate, not semantic validation.
    """
    if not isinstance(formula, str) or not formula.startswith('=') or len(formula) > 2048:
        return False
    if any(c in formula for c in '[]{}#@') or '_xlfn.' in formula or '_xlws.' in formula:
        return False
    try:
        tokens = Tokenizer(formula).items
        if not tokens or ''.join(t.value for t in tokens) != formula[1:]:
            return False
        for token in tokens:
            if token.type == 'OPERAND' and token.subtype == 'RANGE':
                if not _REFERENCE.fullmatch(token.value):
                    return False
                a, b, c, d = range_boundaries(token.value.rsplit('!', 1)[-1])
                if not (1 <= a <= c <= 16384 and 1 <= b <= d <= 1048576):
                    return False
            if token.type == 'FUNC' and token.subtype == 'OPEN':
                if token.value[:-1].upper() in {'INDIRECT', 'OFFSET'}:
                    return False
        return Translator(formula, origin=origin).translate_formula(origin) == formula
    except (ValueError, IndexError, TypeError, TokenizerError, TranslatorError):
        return False


def project(payload, *, formula_cells, style_ids=None, token_count: Callable[[str], int] | None = None):
    """Return either the unchanged matrix or a strictly smaller exact encoding.

    Only row-local spans; no axis transposition or implicit blank elision.
    Selection uses formula syntax and observed cell types. The size gate includes
    the explanation, and independent decoding verifies the complete result.
    """
    original = copy.deepcopy(payload)
    try:
        c1, r1, c2, r2 = _bounds(payload)
        original_bytes = byte_size(original)
    except (ValueError, TypeError, KeyError):
        return Projection(original, 'ineligible_matrix')
    formula_cells = frozenset(formula_cells)
    style_ids = style_ids or {}
    out_rows = []
    total_spans = total_formulas = total_overrides = 0
    for offset, row in enumerate(payload['values']):
        row_number = r1 + offset
        coordinates = [f'{get_column_letter(c)}{row_number}' for c in range(c1, c2+1)]
        eligible = [coord in formula_cells and supported_formula(value, coord)
                    for coord, value in zip(coordinates, row)]

        @lru_cache(maxsize=400)
        def translated(start, end):
            try:
                return Translator(row[start], origin=coordinates[start]).translate_formula(coordinates[end])
            except (ValueError, IndexError, TypeError, TokenizerError, TranslatorError):
                return None

        # Dynamic programming chooses the smallest non-overlapping row encoding.
        # It does not rank which formula is "right" or select a repaired value.
        n = len(row)
        choices = [None] * (n+1)
        choices[n] = (0, [], 0, 0, 0)
        for start in range(n-1, -1, -1):
            tail = choices[start+1]
            best = (byte_size(row[start])+1+tail[0], [row[start], *tail[1]], *tail[2:])
            if eligible[start]:
                exceptions = {}
                matches = 0
                formula_n = 0
                anchor_style = style_ids.get(coordinates[start])
                for end in range(start, n):
                    coord, value = coordinates[end], row[end]
                    if style_ids.get(coord) != anchor_style:
                        break
                    if not eligible[end] and value is not None:
                        break  # constants, unsupported formulas and text are boundaries
                    if value is None and anchor_style is None:
                        break  # no style identity: do not span a blank
                    expected = translated(start, end)
                    if expected is None:
                        break
                    if eligible[end]:
                        formula_n += 1
                    if eligible[end] and expected == value:
                        matches += 1
                    else:
                        exceptions[coord] = value
                    if len(exceptions) > 2:
                        break
                    length = end-start+1
                    if matches < 4 or matches/length < .8 or coord in exceptions:
                        continue
                    span = {'range': f'{coordinates[start]}:{coord}', 'anchor_formula': row[start]}
                    if exceptions:
                        span['other_cells'] = dict(exceptions)
                    tail = choices[end+1]
                    candidate = (byte_size(span)+1+tail[0], [span, *tail[1]],
                                 1+tail[2], formula_n+tail[3], len(exceptions)+tail[4])
                    if candidate[0] < best[0]:
                        best = candidate
            choices[start] = best
        selected = choices[0]
        out_rows.append(selected[1])
        total_spans += selected[2]
        total_formulas += selected[3]
        total_overrides += selected[4]
    if not total_spans:
        return Projection(original, 'no_profitable_spans')
    candidate = copy.deepcopy(original)
    candidate.pop('values')
    candidate.update(encoding=ENCODING, rule=RULE, rows=out_rows)
    candidate_bytes = byte_size(candidate)
    if candidate_bytes > original_bytes * .9 or original_bytes-candidate_bytes < 96:
        return Projection(original, 'overhead_exceeds_savings')
    if len(serialize(candidate)) > len(serialize(original)) * .9:
        return Projection(original, 'character_gate')
    if token_count and token_count(serialize(candidate)) > token_count(serialize(original)) * .9:
        return Projection(original, 'token_gate')
    if serialize(expand(candidate)) != serialize(original):
        # Key order is not a cell fact; use sorted serialization for this check.
        if json.dumps(expand(candidate), sort_keys=True, ensure_ascii=False, allow_nan=False) != json.dumps(original, sort_keys=True, ensure_ascii=False, allow_nan=False):
            raise AssertionError('projection failed exact reconstruction')
    return Projection(candidate, 'compressed', total_spans, total_formulas, total_overrides)


def expand(payload):
    """Independent strict decoder: no missing cell defaults, overlapping spans,
    or unexplained scalar casts. Admitted encodings must round-trip through it.
    """
    if payload.get('encoding') != ENCODING:
        return copy.deepcopy(payload)
    if payload.get('rule') != RULE:
        raise ValueError('unknown encoding semantics')
    c1, r1, c2, r2 = range_boundaries(payload['address'])
    if len(payload['rows']) != r2-r1+1:
        raise ValueError('row count mismatch')
    matrix = []
    for row_number, parts in zip(range(r1, r2+1), payload['rows']):
        row = []
        for part in parts:
            if not isinstance(part, dict):
                row.append(part)
                continue
            if set(part) - {'range', 'anchor_formula', 'other_cells'}:
                raise ValueError('unknown span fields')
            a, b, c, d = range_boundaries(part['range'])
            if not (b == d == row_number and a == c1+len(row) and a <= c <= c2):
                raise ValueError('noncontiguous span')
            origin = f'{get_column_letter(a)}{b}'
            if not supported_formula(part['anchor_formula'], origin):
                raise ValueError('unsupported anchor')
            cells = [f'{get_column_letter(column)}{row_number}' for column in range(a, c+1)]
            overrides = part.get('other_cells', {})
            if not set(overrides).issubset(cells) or origin in overrides:
                raise ValueError('invalid overrides')
            translator = Translator(part['anchor_formula'], origin=origin)
            for cell in cells:
                row.append(overrides[cell] if cell in overrides else translator.translate_formula(cell))
        if len(row) != c2-c1+1:
            raise ValueError('column count mismatch')
        matrix.append(row)
    result = copy.deepcopy(payload)
    result.pop('rows')
    result.pop('rule')
    result.update(encoding='worksheet_matrix_v1', values=matrix)
    _bounds(result)
    return result
