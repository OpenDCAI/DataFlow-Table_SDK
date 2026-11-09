"""Exact, bounded saved-cell formatting and reversible region presentation."""
from __future__ import annotations

import copy
import json
import re
from collections import defaultdict
from typing import Any
from xml.etree import ElementTree as ET

from openpyxl.styles.stylesheet import Stylesheet
from openpyxl.styles.numbers import BUILTIN_FORMATS, BUILTIN_FORMATS_MAX_SIZE
from openpyxl.utils.cell import get_column_letter, range_boundaries

from .workbook_streaming import StreamingWorkbook

ENCODING = 'style_regions_v1'
RULE = 'Every cell in address belongs to exactly one range; styles gives its saved base formatting. No edit is implied.'
COMPONENT_RULE = 'Integer font/fill/border/alignment/protection entries reference the corresponding components list; other style properties are literal.'
COMPONENTS = ('font', 'fill', 'border', 'alignment', 'protection')
MAIN = '{http://schemas.openxmlformats.org/spreadsheetml/2006/main}'


def _a1_range(c1, r1, c2, r2):
    start, end = f'{get_column_letter(c1)}{r1}', f'{get_column_letter(c2)}{r2}'
    return start if start == end else start + ':' + end


def coalesced_style_runs(cell_facts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Shared exact rectangular coalescer for existing typed cell/style facts."""
    grouped = {}
    for fact in cell_facts:
        if not isinstance(fact, dict):
            continue
        coordinate = str(fact.get('cell') or '').replace('$', '').upper()
        try:
            c1, r1, c2, r2 = range_boundaries(coordinate)
        except (TypeError, ValueError):
            continue
        if c1 != c2 or r1 != r2:
            continue
        style = int(fact['style_id']) if fact.get('style_id') is not None else None
        key = style, str(fact.get('content_kind') or '')
        grouped.setdefault(key, {}).setdefault(r1, set()).add(c1)
    result = []
    for (style, kind), rows in sorted(grouped.items(), key=lambda item: (
            item[0][0] is None, -1 if item[0][0] is None else item[0][0], item[0][1])):
        horizontal = []
        for row, columns in sorted(rows.items()):
            start = end = None
            for column in sorted(columns):
                if start is None:
                    start = end = column
                elif column == end + 1:
                    end = column
                else:
                    horizontal.append((row, start, end)); start = end = column
            if start is not None:
                horizontal.append((row, start, end))
        active, rectangles, current = {}, [], None
        for row, c1, c2 in horizontal:
            if current is not None and row != current:
                for span, (start, last) in list(active.items()):
                    if last < row - 1:
                        rectangles.append((span[0], start, span[1], last)); active.pop(span)
            span = c1, c2
            previous = active.get(span)
            active[span] = (previous[0] if previous and previous[1] == row - 1 else row, row)
            current = row
        for span, (start, last) in active.items():
            rectangles.append((span[0], start, span[1], last))
        for bounds in sorted(rectangles, key=lambda x: (x[1], x[0], x[3], x[2])):
            run = {'range': _a1_range(*bounds), 'content_kind': kind}
            if style is not None:
                run['style_id'] = style
            result.append(run)
    return result


def _properties(value):
    """Read supported openpyxl attributes, including false/zero/null and typed colors."""
    if value is None or type(value) in (str, bool, int, float):
        return value
    if isinstance(value, (list, tuple)):
        return [_properties(item) for item in value]
    # Color.rgb is a descriptor when the stored color is theme/indexed/auto.
    if value.__class__.__name__ == 'Color':
        return {'type': value.type, 'value': getattr(value, value.type), 'tint': value.tint}
    names = tuple(value.__attrs__) + tuple(value.__elements__)
    aliases = {'sz': 'size', 'b': 'bold', 'i': 'italic', 'u': 'underline'}
    return {aliases.get(name, name): _properties(getattr(value, name)) for name in names}


def _bounds(payload):
    c1,r1,c2,r2=range_boundaries(payload['address'])
    if not all(type(n) is int for n in (c1,r1,c2,r2)) or not (
            1<=c1<=c2<=16384 and 1<=r1<=r2<=1048576 and c2-c1<20 and r2-r1<50):
        raise ValueError('Style view exceeds bounded rectangle')
    if 'axes' in payload and payload['axes']!={'rows':list(range(r1,r2+1)),
            'columns':[get_column_letter(c) for c in range(c1,c2+1)]}:
        raise ValueError('Style axes disagree with rectangle')
    if not isinstance(payload['styles'],dict) or any(not isinstance(k,str) or not re.fullmatch(r'0|[1-9][0-9]*',k)
            or not isinstance(v,dict) for k,v in payload['styles'].items()):
        raise ValueError('Invalid style catalog')
    return c1,r1,c2,r2


def read_saved_styles(path, sheet, address):
    """Use the existing streaming reader; no Excel, value evaluation or workbook save.

    Cell styles are stored base formats. Row/column defaults remain separate;
    conditional and table formatting are not evaluated into display properties.
    """
    c1, r1, c2, r2 = range_boundaries(address)
    if not (1 <= c1 <= c2 <= 16384 and 1 <= r1 <= r2 <= 1048576) or c2-c1 >= 20 or r2-r1 >= 50:
        raise ValueError('Style view requires a bounded 50-row by 20-column rectangle')
    ids = [[0] * (c2-c1+1) for _ in range(r2-r1+1)]
    rows, columns = [], []
    with StreamingWorkbook(path) as book:
        for cell in book.iter_cells(sheet):
            if c1 <= cell.column <= c2 and r1 <= cell.row <= r2:
                ids[cell.row-r1][cell.column-c1] = cell.style_id
        archive = book.archive
        styles = None; source_xfs = []
        if 'xl/styles.xml' in archive.namelist():
            if archive.getinfo('xl/styles.xml').file_size > 8 * 1024 * 1024:
                raise ValueError('Style metadata exceeds the bounded reader limit; inspect selected properties in Python')
            style_xml = ET.fromstring(archive.read('xl/styles.xml'))
            xfs = style_xml.find(MAIN+'cellXfs')
            source_xfs = list(xfs) if xfs is not None else []
            styles = Stylesheet.from_tree(style_xml)
        # Preserve applicable defaults instead of pretending every blank has
        # default rendered formatting. Only metadata is retained on this pass.
        with archive.open(book.sheet_paths[sheet]) as stream:
            for _, element in ET.iterparse(stream, events=['end']):
                if element.tag == MAIN + 'col':
                    left, right = int(element.get('min')), int(element.get('max'))
                    if left <= c2 and right >= c1:
                        columns.append(dict(element.attrib))
                elif element.tag == MAIN + 'row':
                    row = int(element.get('r'))
                    if r1 <= row <= r2:
                        attrs = {k: v for k, v in element.attrib.items() if k not in {'r', 'spans'}}
                        if attrs:
                            rows.append({'row': row, 'attributes': attrs})
                    element.clear()
        used = {n for row in ids for n in row}
        used.update(int(row['attributes']['s']) for row in rows if 's' in row['attributes'])
        used.update(int(col['style']) for col in columns if 'style' in col)
        catalog = {}
        for index in sorted(used):
            if styles is None:
                if index != 0: raise ValueError('Cell references a missing saved style')
                catalog[str(index)] = {'status': 'not_stored', 'number_format': 'General'}
                continue
            if not 0 <= index < len(styles.cell_styles):
                raise ValueError('Cell references an invalid saved style')
            style = styles.cell_styles[index]
            number_format = (BUILTIN_FORMATS.get(style.numFmtId) if style.numFmtId<BUILTIN_FORMATS_MAX_SIZE
                else styles.number_formats[style.numFmtId-BUILTIN_FORMATS_MAX_SIZE]
                if style.numFmtId-BUILTIN_FORMATS_MAX_SIZE<len(styles.number_formats) else None)
            catalog[str(index)] = {
                'font': _properties(styles.fonts[style.fontId]),
                'fill': _properties(styles.fills[style.fillId]),
                'border': _properties(styles.borders[style.borderId]),
                'alignment': _properties(styles.alignments[style.alignmentId]),
                'protection': _properties(styles.protections[style.protectionId]),
                'number_format': number_format if number_format is not None else
                    {'unavailable':'unresolved_number_format','stored_id':style.numFmtId},
                'quote_prefix': bool(style.quotePrefix), 'pivot_button': bool(style.pivotButton),
                'application': {key:value for key,value in source_xfs[index].attrib.items()
                                if key.startswith('apply') or key=='xfId'}}
    return {'status': 'available', 'encoding': 'cell_styles_v1', 'sheet': sheet, 'address': address,
        'scope': 'Saved cell base formats; application flags and row/column defaults are separate. Conditional/table formatting and named-style inheritance are not evaluated.',
        'axes': {'rows': list(range(r1, r2+1)), 'columns': [get_column_letter(c) for c in range(c1, c2+1)]},
        'styles': catalog, 'style_ids': ids, 'row_defaults': rows, 'column_defaults': columns}


def project(payload):
    """Compress a typed style-index matrix only when its complete encoding is smaller."""
    original = copy.deepcopy(payload)
    if payload.get('encoding') != 'cell_styles_v1': return original
    c1, r1, c2, r2 = _bounds(payload)
    matrix = payload['style_ids']
    if len(matrix) != r2-r1+1 or any(len(row) != c2-c1+1 for row in matrix):
        raise ValueError('Style matrix shape disagrees with its address')
    if any(type(v) is not int or str(v) not in original['styles'] for row in matrix for v in row):
        raise ValueError('Undefined cell style index')
    facts = [{'cell': f'{get_column_letter(c1+c)}{r1+r}', 'style_id': value}
             for r, row in enumerate(matrix) for c, value in enumerate(row)]
    candidate = copy.deepcopy(original); candidate.pop('style_ids')
    groups = defaultdict(list)
    for run in coalesced_style_runs(facts): groups[str(run['style_id'])].append(run['range'])
    candidate.update(encoding=ENCODING, rule=RULE, regions=dict(groups))
    serialize = lambda x: json.dumps(x, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
    # Existing OOXML styles already share these components. Reuse that exact
    # dictionary structure instead of repeating fonts/borders for every style.
    palettes, indices, catalog = {}, {}, {}
    for key, style in original['styles'].items():
        entry = copy.deepcopy(style)
        for field in COMPONENTS:
            if field not in entry: continue
            value = entry[field]; identity = serialize(value)
            slots = indices.setdefault(field, {})
            if identity not in slots:
                slots[identity] = len(palettes.setdefault(field, []))
                palettes[field].append(copy.deepcopy(value))
            entry[field] = slots[identity]
        catalog[key] = entry
    options = [original, candidate]
    if palettes:
        for option in (original, candidate):
            compact = copy.deepcopy(option)
            compact.update(styles=catalog, components=palettes, component_rule=COMPONENT_RULE)
            options.append(compact)
    for option in list(options):
        runs = []
        for row in option.get('row_defaults', []):
            if runs and row['row'] == runs[-1]['last_row'] + 1 and row['attributes'] == runs[-1]['attributes']:
                runs[-1]['last_row'] = row['row']
            else:
                runs.append({'first_row': row['row'], 'last_row': row['row'], 'attributes': row['attributes']})
        if runs:
            compact = copy.deepcopy(option); compact.pop('row_defaults')
            compact['row_default_runs'] = runs
            options.append(compact)
    selected = min(options, key=lambda value: (len(serialize(value).encode('utf8')), len(serialize(value))))
    if len(serialize(selected)) > len(serialize(original)):
        return original
    if expand(selected) != original: raise AssertionError('Style compression changed cell facts')
    return selected


def expand(payload):
    if payload.get('encoding') not in {'cell_styles_v1', ENCODING}: return copy.deepcopy(payload)
    payload = copy.deepcopy(payload)
    c1,r1,c2,r2=_bounds(payload)
    if 'components' in payload:
        if payload.get('component_rule') != COMPONENT_RULE: raise ValueError('Unknown style component semantics')
        for style in payload['styles'].values():
            for field in COMPONENTS:
                if field not in style: continue
                index = style[field]; values = payload['components'].get(field, [])
                if type(index) is not int or not 0 <= index < len(values): raise ValueError('Invalid style component reference')
                style[field] = copy.deepcopy(values[index])
        payload.pop('component_rule'); payload.pop('components')
    if 'row_default_runs' in payload:
        if 'row_defaults' in payload: raise ValueError('Ambiguous row defaults')
        rows = []; previous = 0
        _, first, _, last = range_boundaries(payload['address'])
        for run in payload.pop('row_default_runs'):
            start, end = run['first_row'], run['last_row']
            if type(start) is not int or type(end) is not int or not first <= start <= end <= last or start <= previous:
                raise ValueError('Invalid row-default run')
            rows.extend({'row': row, 'attributes': copy.deepcopy(run['attributes'])} for row in range(start, end+1))
            previous = end
        payload['row_defaults'] = rows
    if payload.get('encoding') != ENCODING:
        matrix=payload['style_ids']
        if not isinstance(matrix,list) or len(matrix)!=r2-r1+1 or any(not isinstance(row,list) or len(row)!=c2-c1+1 for row in matrix):
            raise ValueError('Invalid decoded style matrix')
        if any(type(value) is not int or str(value) not in payload['styles'] for row in matrix for value in row):
            raise ValueError('Undefined decoded cell style')
        return payload
    if payload.get('rule') != RULE: raise ValueError('Unknown style region semantics')
    matrix = [[None] * (c2-c1+1) for _ in range(r2-r1+1)]
    for style, ranges in payload['regions'].items():
        if style not in payload['styles'] or not style.isdigit(): raise ValueError('Undefined style')
        for address in ranges:
            left, top, right, bottom = range_boundaries(address)
            if not (c1 <= left <= right <= c2 and r1 <= top <= bottom <= r2):
                raise ValueError('Style range outside view')
            for r in range(top, bottom+1):
                for c in range(left, right+1):
                    if matrix[r-r1][c-c1] is not None: raise ValueError('Overlapping style regions')
                    matrix[r-r1][c-c1] = int(style)
    if any(v is None for row in matrix for v in row): raise ValueError('Incomplete style regions')
    result = copy.deepcopy(payload); result.pop('rule'); result.pop('regions')
    result.update(encoding='cell_styles_v1', style_ids=matrix)
    return result
