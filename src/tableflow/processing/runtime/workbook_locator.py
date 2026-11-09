"""Literal label locations from saved cells, with explicit scan completeness.

No semantic ranking, workbook mutation, formula evaluation, or implicit fallback.
The caller owns path admission, source version checks and output pagination.
"""
from __future__ import annotations

import zipfile
from pathlib import Path

from .workbook_streaming import StreamingWorkbook

MAX_MATCHES = 10
MAX_CELLS = 100_000
MAX_SHEET_BYTES = 8 * 1024 * 1024
MAX_SCAN_BYTES = 32 * 1024 * 1024


def locate_labels(source: Path, query: str, *, sheet: str | None = None,
                  bounds: tuple[int, int, int, int] | None = None) -> dict:
    """Search literal, non-formula text; preserve duplicates and original spelling."""
    if not isinstance(query, str) or not query.strip() or len(query) > 160:
        raise ValueError('find requires 1..160 characters of nonblank literal text')
    # StreamingWorkbook loads these small shared parts eagerly. Check first;
    # oversized inputs remain available through ordinary Python inspection.
    with zipfile.ZipFile(source) as archive:
        for name, cap in (('xl/sharedStrings.xml', 8*1024*1024),
                          ('xl/styles.xml', 2*1024*1024), ('xl/workbook.xml', 1024*1024),
                          ('xl/_rels/workbook.xml.rels', 1024*1024)):
            if name in archive.namelist() and archive.getinfo(name).file_size > cap:
                return {'status':'unavailable', 'reason':'locator_metadata_limit', 'complete':False}
    needle = query.casefold()
    hits, remaining = [], []
    scanned_cells = scanned_bytes = 0
    with StreamingWorkbook(source) as book:
        if sheet is not None:
            from .workbook_evidence_store import _resolve_sheet_name
            resolved, resolution = _resolve_sheet_name(book.sheet_names, sheet)
            if resolved is None:
                raise ValueError('Requested sheet is '+resolution+': '+sheet)
            sheets = [resolved]
        else:
            sheets = book.sheet_names
        for name in sheets:
            size = book.archive.getinfo(book.sheet_paths[name]).file_size
            if size > MAX_SHEET_BYTES:
                remaining.append({'sheet':name, 'reason':'sheet_xml_limit'})
                continue
            if scanned_bytes + size > MAX_SCAN_BYTES:
                remaining.append({'sheet':name, 'reason':'scan_bytes_limit'})
                break
            scanned_bytes += size
            exhausted = False
            for cell in book.iter_cells(name):
                scanned_cells += 1
                if scanned_cells > MAX_CELLS:
                    remaining.append({'sheet':name, 'reason':'scan_cells_limit'})
                    exhausted = True
                    break
                if bounds:
                    c1, r1, c2, r2 = bounds
                    if not (r1 <= cell.row <= r2 and c1 <= cell.column <= c2):
                        continue
                if cell.formula is not None or cell.data_type == 'e' or not isinstance(cell.value, str):
                    continue
                if needle not in cell.value.casefold():
                    continue
                if len(hits) == MAX_MATCHES:
                    remaining.append({'sheet':name, 'reason':'match_limit'})
                    exhausted = True
                    break
                hits.append({'sheet':name, 'cell':cell.coordinate, 'value':cell.value})
            if exhausted:
                break
    result = {'status':'available', 'find':query, 'matching':'literal_case_insensitive',
              'matches':hits, 'complete':not remaining}
    if remaining:
        result['incomplete_scan'] = remaining[:8]
        if len(remaining) > 8:
            result['additional_skipped_sheets'] = len(remaining)-8
    return result
