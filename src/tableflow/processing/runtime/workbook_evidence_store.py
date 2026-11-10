"""Objective workbook evidence shared by inspection and candidate feedback.

The runtime deliberately does not infer business targets or judge whether a
formula is correct.  It exposes exact cell facts and static reference edges so
the model can locate, execute, observe, and revise workbook edits with fewer
serial inspection turns.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
from collections import defaultdict, deque, OrderedDict
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from pathlib import Path
from threading import RLock
from typing import Any, Iterable
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter
from openpyxl.utils.cell import range_boundaries

from .formula_semantics import _formula_references
from .workbook_sheet_roles import formula_shape
from .workbook_streaming import (
    StreamingWorkbook, is_large_workbook_package, _workbook_catalog, _part_relationships,
)
from .workbook_contract import (
    CONTRACT_SCHEMA_VERSION, build_cell_fact, date_system_from_openpyxl, structured_formula,
)
from .workbook_state import (
    SUPPORTED_OBJECT_KINDS,
    WorkbookReadRequest,
    WorkbookState,
)


WORKBOOK_EVIDENCE_SUFFIXES = frozenset({".xlsx", ".xlsm", ".xltx", ".xltm"})
_MAX_CELL_REQUESTS = 32
_MAX_CONTEXT_RADIUS = 3
_MAX_NEAREST_SCAN = 80
_MAX_REFERENCE_FACTS = 32
_MAX_NEARBY_TEXT = 4
_NEARBY_TEXT_LEFT = 8
_NEARBY_TEXT_ABOVE = 12
_MAX_OBJECT_RESPONSE_BYTES = 64_000
_NO_CACHED_VALUE = object()


def _candidate_identity_projection(records: Iterable[dict[str, Any]]) -> tuple[dict[str, Any], ...]:
    """Return bounded identities for an ambiguous saved-object selector.

    A name is not a sufficient object identity in an Excel workbook: the
    same name can occur on more than one sheet (or be repeated by a reader).
    Returning the exact factual candidates lets the caller choose an
    ``object_id`` without making the evidence layer guess which one was
    intended.  Paths, hashes and object payloads are deliberately excluded.
    """

    projected: list[dict[str, Any]] = []
    for record in records:
        if not isinstance(record, dict):
            continue
        item = {
            key: record[key]
            for key in ("kind", "id", "name", "sheet", "location")
            if record.get(key) not in (None, "")
        }
        if item and item not in projected:
            projected.append(item)
        if len(projected) >= 50:
            break
    return tuple(projected)


def _raw_chart_definitions(path: Path, sheet: str) -> list[dict[str, Any]]:
    """Follow package relationships, not chart filenames or title guesses.

    openpyxl maps the explicit marker symbol 'none' to Python None and drops
    drawing object names. Retain these few raw facts in its reader order;
    callers use them only when chart and series counts agree.
    """
    main = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
    rel = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
    drawing = 'http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing'
    chart_ns = 'http://schemas.openxmlformats.org/drawingml/2006/chart'
    result = []
    with ZipFile(path) as archive:
        sheets, _, _ = _workbook_catalog(archive)
        entry = sheets[sheet]
        sheet_tree = ElementTree.fromstring(archive.read(entry))
        sheet_rels = _part_relationships(archive, entry)
        for reference in sheet_tree.findall(f'{{{main}}}drawing'):
            part = sheet_rels[reference.attrib[f'{{{rel}}}id']]
            tree = ElementTree.fromstring(archive.read(part))
            targets = _part_relationships(archive, part)
            # Same documented-in-source grouping used by openpyxl's reader.
            for anchor_type in ('absoluteAnchor', 'oneCellAnchor', 'twoCellAnchor'):
                for anchor in tree.findall(f'{{{drawing}}}{anchor_type}'):
                    reference = anchor.find(f'.//{{{chart_ns}}}chart')
                    if reference is None:
                        continue
                    root = ElementTree.fromstring(archive.read(targets[reference.attrib[f'{{{rel}}}id']]))
                    name = anchor.find(f'.//{{{drawing}}}cNvPr')
                    items = []
                    for series in root.findall(f'.//{{{chart_ns}}}ser'):
                        title = series.find(f'{{{chart_ns}}}tx')
                        literal = series.find(f'{{{chart_ns}}}tx/{{{chart_ns}}}v')
                        reference = series.find(f'{{{chart_ns}}}tx/{{{chart_ns}}}strRef/{{{chart_ns}}}f')
                        title_fact = ({'source_kind': 'literal', 'value': literal.text or ''}
                            if literal is not None else
                            {'source_kind': 'strRef', 'formula': reference.text}
                            if reference is not None and reference.text else None)
                        marker = series.find(f'{{{chart_ns}}}marker/{{{chart_ns}}}symbol')
                        smooth = series.find(f'{{{chart_ns}}}smooth')
                        symbol = marker.get('val') if marker is not None else None
                        trends = series.findall(f'{{{chart_ns}}}trendline')
                        def trend_value(node, tag, kind=str):
                            child = node.find(f'{{{chart_ns}}}{tag}')
                            if child is None:
                                return None
                            value = child.get('val') if 'val' in child.attrib else child.text
                            if kind is str:
                                return value or ''
                            return value in (None, '1', 'true') if kind is bool else kind(value)
                        items.append({
                            'title': title_fact,
                            'title_status': ('observed' if title_fact is not None else
                                             'absent' if title is None else 'unavailable'),
                            'markers': 'automatic' if symbol == 'auto' else symbol,
                            'marker_presence': 'explicit' if marker is not None else 'unspecified',
                            'smooth': (smooth.get('val', '1') in ('1', 'true')) if smooth is not None else None,
                            # openpyxl models one Trendline, but OOXML allows
                            # several per series. Retain the actual saved set.
                            'trendlines': [{
                                'type': trend_value(t, 'trendlineType'), 'name': trend_value(t, 'name'),
                                'order': trend_value(t, 'order', int), 'period': trend_value(t, 'period', int),
                                'forward': trend_value(t, 'forward', float), 'backward': trend_value(t, 'backward', float),
                                'intercept': trend_value(t, 'intercept', float),
                                'display_equation': trend_value(t, 'dispEq', bool),
                                'display_r_squared': trend_value(t, 'dispRSqr', bool),
                            } for t in trends[:20]],
                            'trendlines_truncated': len(trends) > 20,
                        })
                    result.append({'native_name': name.get('name') if name is not None else None,
                                   'series': items})
    return result
_FORMULA_ERROR_CACHE_VALUES = frozenset(
    {
        "#NULL!",
        "#DIV/0!",
        "#VALUE!",
        "#REF!",
        "#NAME?",
        "#NUM!",
        "#N/A",
        "#GETTING_DATA",
        "#SPILL!",
        "#CALC!",
        "#FIELD!",
        "#BLOCKED!",
        "#UNKNOWN!",
    }
)
_PAGED_OBJECT_FIELDS = frozenset({
    "merged_ranges",
    "filter_columns",
    "series",
    "rules",
    "row_fields", "column_fields", "page_fields", "data_fields",
})


def _utf8_size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, default=str).encode("utf-8"))


def _fit_object_response(payload: dict[str, Any], *, max_bytes: int = _MAX_OBJECT_RESPONSE_BYTES) -> dict[str, Any]:
    """Keep object observations valid JSON and within one predictable budget.

    We drop optional detail before dropping object identities.  The response is
    a Python object until the caller serializes it, so no byte slicing can ever
    leave a malformed JSON fragment.  ``response_truncated`` is distinct from
    the normal object/property pagination flags.
    """

    if _utf8_size(payload) <= max_bytes:
        return payload
    payload["response_truncated"] = True
    payload["response_limit_bytes"] = max_bytes
    omitted: list[str] = []
    optional_fields = (
        "series",
        "rules",
        "filter_columns",
        "merged_ranges",
        "sort_state",
        "formula",
        "attr_text",
    )
    for record in payload.get("objects") or []:
        if not isinstance(record, dict):
            continue
        for field_name in optional_fields:
            if field_name in record:
                record.pop(field_name, None)
                omitted.append(field_name)
    if omitted:
        payload["omitted_fields"] = sorted(set(omitted), key=str.casefold)
    if _utf8_size(payload) <= max_bytes:
        return payload

    objects = list(payload.get("objects") or [])
    original_count = len(objects)
    page_start = int(payload.get("next_offset") or payload.get("total_count") or original_count) - original_count
    while len(objects) > 1 and _utf8_size(payload) > max_bytes:
        objects = objects[: max(1, len(objects) // 2)]
        payload["objects"] = objects
    if len(objects) < original_count:
        payload["next_offset"] = page_start + len(objects)
        payload["status"] = "truncated"
        payload["truncated"] = True
    if len(objects) < int(payload.get("total_count") or len(objects)):
        payload["objects_omitted_by_bytes"] = max(
            0, int(payload.get("total_count") or 0) - len(objects)
        )
    if _utf8_size(payload) <= max_bytes:
        return payload

    # Object identities are still useful when detail cannot fit.  Preserve the
    # stable identity/location fields and explicitly record omitted detail.
    payload["objects"] = [
        {
            key: record.get(key)
            for key in ("kind", "id", "name", "sheet", "location")
            if key in record
        }
        for record in objects
        if isinstance(record, dict)
    ]
    payload["object_detail_omitted"] = True
    return payload


def _visible_scalar(value: Any, *, limit: int = 240) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    metadata = structured_formula(value)
    if metadata is not None:
        return metadata
    if not isinstance(value, str):
        formula = _formula_text(value)
        if formula is not None:
            return formula
    text = str(value)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _formula_text(value: Any) -> str | None:
    if isinstance(value, str) and value.startswith("="):
        return value
    text = getattr(value, "text", None)
    return text if isinstance(text, str) and text.startswith("=") else None


def _openpyxl_formula_text(cell: Any) -> str | None:
    """Read formula identity from storage typing, never from a text prefix.

    A literal such as '=A1' is valid spreadsheet text. Array formulas retain
    openpyxl's formula type and are handled by the existing text extractor.
    """
    return _formula_text(cell.value) if cell.data_type == "f" else None


def _cached_formula_is_error(value: Any, *, data_type: Any = None) -> bool:
    """Recognize an Excel error only when the reader supplied error typing.

    A user may legitimately store the text ``"#REF!"`` in a formula result
    cache (for example a formula returning a label).  The OOXML ``t="e"``
    marker, or an equivalent explicitly typed native observation, is the
    authority; the spelling of a string is only a code detail once that type
    is known.
    """

    normalized_type = str(data_type or "").strip().casefold()
    return (
        normalized_type in {"e", "error"}
        and isinstance(value, str)
        and value.strip().upper() in _FORMULA_ERROR_CACHE_VALUES
    )


def _formula_cache_status(
    *,
    cached_value: Any,
    cache_present: bool,
    cache_value_present: bool,
    cache_data_type: Any,
) -> str:
    """Classify a saved formula cache without treating an empty ``<v>`` as calculated."""

    if not cache_present:
        return "formula_cache_unavailable"
    normalized_type = str(cache_data_type or "").strip().casefold()
    if normalized_type in {"e", "error"}:
        return "saved_workbook_cache_error" if cache_value_present else "saved_workbook_cache_error_unknown"
    if normalized_type == "str" and cached_value in (None, ""):
        # The same empty <v/> bytes occur for legitimate empty text results
        # and missing caches (including numeric shared formulas). Do not
        # guess from formula spelling or silently promote type to evidence.
        return "saved_workbook_cache_empty_ambiguous"
    if not cache_value_present:
        return "formula_cache_unavailable"
    if normalized_type in {"str", "inlinestr"} and cached_value in (None, ""):
        return "saved_workbook_cache_blank"
    return "saved_workbook_cache"


def _formula_cache_value(
    cached_value: Any,
    *,
    cache_value_present: bool,
    cache_data_type: Any,
) -> Any:
    """Preserve an explicit empty text result while keeping unknown values absent."""

    normalized_type = str(cache_data_type or "").strip().casefold()
    if cache_value_present and normalized_type == "inlinestr" and cached_value is None:
        return ""
    return cached_value


def _public_cell_id(sheet: str, coordinate: str) -> str:
    return f"{sheet}!{coordinate.replace('$', '').upper()}"


def _cell_key(sheet: str, coordinate: str) -> tuple[str, str]:
    return sheet.casefold(), coordinate.replace("$", "").upper()


def _split_formula_cell_id(cell_id: str) -> tuple[str, str] | None:
    text = str(cell_id or "")
    if "!" not in text:
        return None
    sheet, coordinate = text.rsplit("!", 1)
    # Worksheet whitespace is identity, not presentation. Decode one pair of
    # formula quotes only; structured requests below already carry raw names.
    if len(sheet) >= 2 and sheet.startswith("'") and sheet.endswith("'"):
        sheet = sheet[1:-1].replace("''", "'")
    coordinate = coordinate.strip().replace("$", "").upper()
    try:
        min_col, min_row, max_col, max_row = range_boundaries(coordinate)
    except (TypeError, ValueError):
        return None
    if not sheet or min_col is None or min_row is None or min_col != max_col or min_row != max_row:
        return None
    return sheet, coordinate


def _normalize_cell_request(item: Any) -> tuple[str, str] | None:
    if isinstance(item, str):
        return _split_formula_cell_id(item)
    if not isinstance(item, dict):
        return None
    sheet = str(item.get("sheet") or "")
    coordinate = str(item.get("cell") or item.get("coordinate") or "").strip()
    if not sheet or not coordinate:
        return None
    # Quote raw identity before using the formula-address parser. In
    # particular, a literal doubled apostrophe must not be unescaped twice.
    quoted_sheet = "'" + sheet.replace("'", "''") + "'"
    return _split_formula_cell_id(f"{quoted_sheet}!{coordinate}")


def _resolve_sheet_name(available: Iterable[str], requested: str) -> tuple[str | None, str]:
    names = list(available)
    if requested in names:
        return requested, "exact"
    folded = [name for name in names if name.casefold() == requested.casefold()]
    if len(folded) == 1:
        return folded[0], "casefold"
    return None, "ambiguous" if folded else "missing"


def _merged_range_for_coordinate(ranges: Iterable[Any], coordinate: str) -> str | None:
    min_col, min_row, _max_col, _max_row = range_boundaries(coordinate)
    for merged in ranges:
        try:
            if min_col >= merged.min_col and min_col <= merged.max_col and min_row >= merged.min_row and min_row <= merged.max_row:
                return str(merged)
        except AttributeError:
            try:
                left, top, right, bottom = range_boundaries(str(merged))
            except (TypeError, ValueError):
                continue
            if left <= min_col <= right and top <= min_row <= bottom:
                return str(merged)
    return None


def _color_fact(color: Any) -> str:
    if color is None:
        return ""
    color_type = str(getattr(color, "type", "") or "")
    if color_type == "rgb" and getattr(color, "rgb", None):
        return f"rgb:{color.rgb}"
    if color_type == "theme" and getattr(color, "theme", None) is not None:
        return f"theme:{color.theme}:{float(getattr(color, 'tint', 0) or 0):g}"
    if color_type == "indexed" and getattr(color, "indexed", None) is not None:
        return f"indexed:{color.indexed}"
    return color_type


def _style_fact(cell: Any) -> dict[str, Any]:
    return {
        "font": {
            "bold": bool(cell.font.bold),
            "italic": bool(cell.font.italic),
            "color": _color_fact(cell.font.color),
        },
        "fill": {
            "type": str(cell.fill.fill_type or ""),
            "foreground": _color_fact(cell.fill.fgColor),
            "background": _color_fact(cell.fill.bgColor),
        },
        "border": {
            # OOXML border sides are optional. Absence means no border, not
            # a corrupt workbook or a failed fact query.
            side: str(getattr(getattr(cell.border, side), "style", None) or "")
            for side in ("left", "right", "top", "bottom")
        },
        "alignment": {
            "horizontal": str(cell.alignment.horizontal or ""),
            "vertical": str(cell.alignment.vertical or ""),
            "wrap_text": bool(cell.alignment.wrap_text),
        },
        "locked": bool(cell.protection.locked),
    }


def _basic_openpyxl_fact(
    cell: Any,
    *,
    include_style_detail: bool = False,
    date_system: int | None = None,
    source: str = "openpyxl_formula_view",
    cached_value: Any = _NO_CACHED_VALUE,
    cache_present: bool | None = None,
    cache_value_present: bool | None = None,
    cache_data_type: str | None = None,
) -> dict[str, Any]:
    formula = _openpyxl_formula_text(cell)
    raw_cell_value = cell.value
    fact_kwargs: dict[str, Any] = {
        "coordinate": str(cell.coordinate),
        # Keep the reader object for storage classification. The legacy
        # top-level value is restored below so datetime display stays backward
        # compatible while storage.type remains Excel's numeric date storage.
        "value": raw_cell_value,
        "formula": formula or None,
        "data_type": str(cell.data_type or ""),
        "style_id": int(cell.style_id or 0),
        "number_format": str(cell.number_format or "General"),
        "has_style": bool(cell.has_style),
        "raw_value": raw_cell_value,
        "raw_value_exact": not isinstance(raw_cell_value, (datetime, date, time, timedelta)),
        "date_system": date_system,
        "source": source,
    }
    if formula is not None or structured_formula(raw_cell_value) is not None:
        if cache_present is True:
            value_present = (
                bool(cache_value_present)
                if cache_value_present is not None
                else cached_value is not _NO_CACHED_VALUE and cached_value is not None
            )
            typed_value = None if cached_value is _NO_CACHED_VALUE else _formula_cache_value(
                cached_value,
                cache_value_present=value_present,
                cache_data_type=cache_data_type,
            )
            status = _formula_cache_status(
                cached_value=typed_value,
                cache_present=True,
                cache_value_present=value_present,
                cache_data_type=cache_data_type,
            )
            if status not in {"formula_cache_unavailable", "saved_workbook_cache_empty_ambiguous"}:
                fact_kwargs["calculated_value"] = typed_value
            fact_kwargs["calculation_status"] = status
        elif cache_present is False:
            fact_kwargs["calculation_status"] = "formula_cache_unavailable"
    fact = build_cell_fact(
        **fact_kwargs,
    )
    fact["value"] = _visible_scalar(raw_cell_value)
    if include_style_detail and cell.has_style:
        fact["style"] = _style_fact(cell)
    return fact


def _basic_stream_fact(
    cell: Any,
    number_format: str,
    *,
    date_system: int | None = None,
) -> dict[str, Any]:
    formula = str(cell.formula) if cell.formula is not None else None
    cached_value = cell.value if formula is not None else None
    cache_present = (
        cell.formula_cache_present
        if formula is not None
        else None
    )
    cache_value_present = (
        cell.formula_cache_value_present
        if formula is not None
        else None
    )
    if formula is not None and cache_present is None:
        cache_present = cached_value is not None
    if formula is not None and cache_value_present is None:
        cache_value_present = bool(cache_present and cached_value is not None)
    cache_type = str(cell.data_type or "")
    typed_cache_value = _formula_cache_value(
        cached_value,
        cache_value_present=bool(cache_value_present),
        cache_data_type=cache_type,
    )
    cache_status = (
        _formula_cache_status(
            cached_value=typed_cache_value,
            cache_present=bool(cache_present),
            cache_value_present=bool(cache_value_present),
            cache_data_type=cache_type,
        )
        if formula is not None
        else "constant"
    )
    fact_kwargs: dict[str, Any] = {
        "coordinate": str(cell.coordinate),
        "value": _visible_scalar(formula if formula is not None else cell.value),
        "formula": formula,
        "data_type": "f" if formula is not None else str(cell.data_type or ""),
        "style_id": int(cell.style_id or 0),
        "number_format": str(number_format or "General"),
        "has_style": bool(int(cell.style_id or 0)),
        # Formula text is the stable stored expression; a streaming reader's
        # ``value`` is the OOXML cached result and is therefore reported
        # separately as a cache observation.
        "raw_value": formula if formula is not None else cell.value,
        "raw_value_exact": True,
        "date_system": date_system,
        "source": "streaming_ooxml",
        "calculation_status": (
            {
                "saved_workbook_cache": "streaming_cached_value",
                "saved_workbook_cache_blank": "streaming_cached_value_blank",
                "saved_workbook_cache_error": "streaming_cached_error",
                "saved_workbook_cache_error_unknown": "streaming_cached_error_unknown",
            }.get(cache_status, cache_status)
            if formula is not None
            else "constant"
        ),
    }
    # Neither a missing payload nor an ambiguous typed-empty cache proves a
    # calculated value. Explicit inline text results remain representable.
    if (formula is not None and cache_present and cache_value_present
            and cache_status != "saved_workbook_cache_empty_ambiguous"):
        fact_kwargs["calculated_value"] = typed_cache_value
    return build_cell_fact(
        **fact_kwargs,
    )


@dataclass(frozen=True)
class _FormulaRecord:
    sheet: str
    coordinate: str
    formula: str
    references: tuple[tuple[str, str], ...]
    unresolved: tuple[str, ...]


@dataclass(frozen=True)
class _FormulaCacheRecord:
    """One formula cell's saved OOXML cache observation.

    ``present`` is deliberately separate from ``value``.  A missing ``<v>``
    and a present-but-empty cached result both deserialize to ``None`` in some
    readers, but they are different workbook facts.
    """

    value: Any
    present: bool
    value_present: bool = False
    data_type: str = ""
    formula: str = ""


@dataclass(frozen=True)
class _WorkbookIdentity:
    """Internal content identity used to keep one evidence read coherent."""

    size: int
    mtime_ns: int
    device: int
    inode: int
    sha256: str

    @property
    def signature(self) -> tuple[int, int, int, int, str]:
        return (self.size, self.mtime_ns, self.device, self.inode, self.sha256)


def _stat_identity(stat_result: Any) -> tuple[int, int, int, int]:
    return (
        int(getattr(stat_result, "st_size", 0)),
        int(getattr(stat_result, "st_mtime_ns", 0)),
        int(getattr(stat_result, "st_dev", 0)),
        int(getattr(stat_result, "st_ino", 0)),
    )


def _read_workbook_identity(path: Path) -> _WorkbookIdentity:
    """Capture a content identity, retrying a bounded path replacement race.

    Size and timestamps remain useful cache keys, but are not sufficient: a
    replaced file can preserve both.  The digest is kept internal and never
    included in model-facing facts.  The descriptor and path stat checks make
    the digest itself correspond to the file that is currently named by the
    path.
    """

    for _attempt in range(2):
        with path.open("rb") as stream:
            descriptor_before = _stat_identity(os.fstat(stream.fileno()))
            digest = hashlib.sha256()
            for chunk in iter(lambda: stream.read(1_048_576), b""):
                digest.update(chunk)
            descriptor_after = _stat_identity(os.fstat(stream.fileno()))
        path_stat = _stat_identity(path.stat())
        if descriptor_before == descriptor_after == path_stat:
            return _WorkbookIdentity(
                size=descriptor_after[0],
                mtime_ns=descriptor_after[1],
                device=descriptor_after[2],
                inode=descriptor_after[3],
                sha256=digest.hexdigest(),
            )
    raise RuntimeError("workbook_changed_during_version_check")


@dataclass(frozen=True)
class _FormulaCacheIndex:
    signature: tuple[int, int, int, int, str]
    cells: dict[tuple[str, str], _FormulaCacheRecord]


@dataclass(frozen=True)
class _FormulaIndex:
    signature: tuple[int, int, int, int, str]
    sheet_names: tuple[str, ...]
    formulas: dict[tuple[str, str], _FormulaRecord]
    dependents: dict[tuple[str, str], tuple[tuple[str, str], ...]]
    cycles: tuple[tuple[tuple[str, str], ...], ...]
    iterative_calculation_enabled: bool | None


def _iterative_calculation_enabled(path: Path) -> bool | None:
    """Read Excel's explicit circular-calculation policy from OOXML.

    ``iterate`` is false by default when ``calcPr`` or the attribute is absent.
    ``None`` is reserved for a package that could not be inspected, so an
    infrastructure/parser problem can never be promoted to a safety verdict.
    """

    try:
        with ZipFile(path) as package:
            workbook_xml = package.read("xl/workbook.xml")
        root = ElementTree.fromstring(workbook_xml)
    except (BadZipFile, KeyError, OSError, ElementTree.ParseError):
        return None
    for element in root.iter():
        if str(element.tag).rsplit("}", 1)[-1] != "calcPr":
            continue
        raw = element.attrib.get("iterate")
        if raw is None:
            return False
        return str(raw).strip().casefold() in {"1", "true", "on", "yes"}
    return False


class WorkbookEvidenceStore:
    """Per-agent-session cache for exact workbook facts and static references."""

    def __init__(self) -> None:
        self._formula_indexes: dict[str, _FormulaIndex] = {}
        self._formula_cache_indexes: dict[str, _FormulaCacheIndex] = {}
        self._object_states: dict[tuple[Any, ...], dict[str, Any]] = {}
        self._content_formula_indexes: OrderedDict[str, _FormulaIndex] = OrderedDict()
        self._checked_evidence: OrderedDict[tuple[Any, ...], dict[str, Any]] = OrderedDict()
        self._sheet_extents: OrderedDict[tuple[Any, ...], dict[str, Any]] = OrderedDict()
        self._sheet_extent_lock = RLock()
        self.reuse_counts = {
            "formula_index": 0,
            "check": 0,
            "sheet_extent_scan": 0,
            "sheet_extent_reuse": 0,
        }
        self._calculated_sources: dict[str, tuple[Path, str]] = {}

    def cached_sheet_extent(
        self,
        path: str | Path,
        sheet_name: str,
        *,
        mode: str,
        compute,
        identity_signature: tuple[int, int, int, int, str] | None = None,
    ) -> dict[str, Any]:
        """Reuse exact immutable extent/count facts for one workbook version.

        The cache retains only bounded metadata; it never keeps a ZIP handle,
        COM object, cell values, or a mutable workbook. Full content identity
        is part of the key so same-size/same-time replacements do not collide.
        """

        workbook_path = self._validated_path(path)
        signature = identity_signature or _read_workbook_identity(workbook_path).signature
        key = (
            str(workbook_path).casefold(),
            signature,
            str(sheet_name).casefold(),
            str(mode),
        )
        with self._sheet_extent_lock:
            cached = self._sheet_extents.get(key)
            if cached is not None:
                self.reuse_counts["sheet_extent_reuse"] += 1
                self._sheet_extents.move_to_end(key)
                return copy.deepcopy(cached)
            result = compute()
            if not isinstance(result, dict):
                raise TypeError("sheet extent computation must return a dictionary")
            if _read_workbook_identity(workbook_path).signature != signature:
                raise RuntimeError("workbook_changed_during_extent_scan")
            stored = copy.deepcopy(result)
            self._sheet_extents[key] = stored
            self._sheet_extents.move_to_end(key)
            self.reuse_counts["sheet_extent_scan"] += 1
            while len(self._sheet_extents) > 32:
                self._sheet_extents.popitem(last=False)
            return copy.deepcopy(stored)

    def register_calculated_copy(self, raw_path, calculated_path):
        raw = self._validated_path(raw_path)
        derived = self._validated_path(calculated_path)
        self._calculated_sources[_read_workbook_identity(raw).sha256] = (
            derived, _read_workbook_identity(derived).sha256)

    def overlay_preview_calculation(self, path, sheet, facts):
        """Apply the same derived-value semantics to an existing range reader.

        No new reader, altered range, permission change, or implicit Excel call.
        Storage, formatting and dependency facts remain those of the raw file.
        """
        if not self._calculated_sources:
            return facts
        signature = _read_workbook_identity(Path(path)).signature
        projected = [dict(fact, sheet=sheet) for fact in copy.deepcopy(facts)]
        self._overlay_calculated_facts(path, projected, signature)
        for fact in projected:
            fact.pop("sheet", None)
        return projected

    def _overlay_calculated_facts(self, path, facts, signature):
        if not any(fact.get("formula") for fact in facts):
            return
        registration = self._calculated_sources.get(signature[-1])
        if registration is None:
            return
        derived, expected = registration
        try:
            identity = _read_workbook_identity(derived)
            if identity.sha256 != expected:
                return
            if is_large_workbook_package(derived):
                requested = [(str(fact.get("sheet", "")), str(fact.get("cell", ""))) for fact in facts if fact.get("formula")]
                streamed, _ = self._inspect_streaming(derived, requested, radius=0)
                streamed_map = {_cell_key(item["sheet"], item["cell"]): item for item in streamed}
                cache = None
            else:
                cache = self._formula_cache_index(derived, signature=identity.signature)
            # Check again before publishing: external writers cannot mix versions.
            if _read_workbook_identity(derived).signature != identity.signature:
                return
        except (OSError, ValueError, RuntimeError, BadZipFile):
            return
        for fact in facts:
            if cache is None:
                calculated = streamed_map.get(_cell_key(str(fact.get("sheet", "")), str(fact.get("cell", ""))), {})
                if not fact.get("formula") or calculated.get("formula") != fact["formula"]:
                    continue
                for target in (fact, fact.setdefault("storage", {})):
                    target.pop("calculated_value", None)
                    target["calculation_status"] = calculated["calculation_status"]
                    if "calculated_value" in calculated:
                        target["calculated_value"] = calculated["calculated_value"]
                continue
            record = cache.cells.get(_cell_key(str(fact.get("sheet", "")), str(fact.get("cell", ""))))
            if record is None or not fact.get("formula") or record.formula != fact["formula"]:
                continue
            value = _formula_cache_value(record.value, cache_value_present=record.value_present, cache_data_type=record.data_type)
            status = _formula_cache_status(cached_value=value, cache_present=record.present,
                cache_value_present=record.value_present, cache_data_type=record.data_type)
            fact["calculation_status"] = status
            storage = fact.setdefault("storage", {})
            storage["calculation_status"] = status
            fact.pop("calculated_value", None)
            storage.pop("calculated_value", None)
            if record.present and record.value_present and status != "saved_workbook_cache_empty_ambiguous":
                fact["calculated_value"] = value
                storage["calculated_value"] = value

    def cached_check(self, kind, paths, parameters, compute):
        """Reuse exactly the same check, never a weaker approximation of it.

        Full content identities are checked on both sides of a fresh read.
        Published copies can reuse content evidence; names stay in the key
        because some existing reports expose filenames. Failure is not cached.
        """
        resolved = [self._validated_path(path) for path in paths]
        identities = [_read_workbook_identity(path).signature for path in resolved]
        key = ("runtime-r1", kind, tuple((path.name, sig[-1]) for path, sig in zip(resolved, identities)),
               json.dumps(parameters, sort_keys=True, default=str))
        if key in self._checked_evidence:
            self.reuse_counts["check"] += 1
            self._checked_evidence.move_to_end(key)
            return copy.deepcopy(self._checked_evidence[key])
        result = compute()
        if [_read_workbook_identity(path).signature for path in resolved] != identities:
            raise RuntimeError("workbook_changed_during_evidence_check")
        if isinstance(result, dict) and result.get("applicable", True) and not result.get("error"):
            self._checked_evidence[key] = copy.deepcopy(result)
            while len(self._checked_evidence) > 32:
                self._checked_evidence.popitem(last=False)
        return result

    @staticmethod
    def _validated_path(path: str | Path) -> Path:
        workbook_path = Path(path).resolve()
        if workbook_path.suffix.casefold() not in WORKBOOK_EVIDENCE_SUFFIXES:
            raise ValueError(f"unsupported workbook evidence input: {workbook_path.suffix}")
        if not workbook_path.is_file():
            raise FileNotFoundError(workbook_path)
        return workbook_path

    def _formula_index(
        self,
        path: str | Path,
        *,
        signature: tuple[int, int, int, int, str] | None = None,
    ) -> _FormulaIndex:
        workbook_path = self._validated_path(path)
        signature = signature or _read_workbook_identity(workbook_path).signature
        cache_key = str(workbook_path).casefold()
        cached = self._formula_indexes.get(cache_key)
        if cached is not None and cached.signature == signature:
            return cached

        content_cached = self._content_formula_indexes.get(signature[-1])
        if content_cached is not None:
            self.reuse_counts["formula_index"] += 1
            self._content_formula_indexes.move_to_end(signature[-1])
            index = replace(content_cached, signature=signature)
            self._formula_indexes[cache_key] = index
            return index

        formulas: dict[tuple[str, str], _FormulaRecord] = {}
        sheet_names: list[str] = []
        with StreamingWorkbook(workbook_path) as workbook:
            sheet_names = list(workbook.sheet_names)
            canonical_sheets = {name.casefold(): name for name in sheet_names}
            # Static reference resolution here depends only on formula text,
            # its sheet, and the exact sheet-name directory (not cell values).
            # Reuse immutable records, not a previous version's graph/cycles.
            previous = next((index for index in reversed(self._content_formula_indexes.values())
                             if index.sheet_names == tuple(sheet_names)), None)
            normalized_cache: dict[str, tuple[str, str] | None] = {}
            for sheet_name in sheet_names:
                for cell in workbook.iter_cells(sheet_name):
                    if not cell.formula:
                        continue
                    key = _cell_key(sheet_name, cell.coordinate)
                    prior = previous.formulas.get(key) if previous is not None else None
                    if prior is not None and prior.sheet == sheet_name and prior.formula == cell.formula:
                        formulas[key] = prior
                        continue
                    references, unresolved = _formula_references(cell.formula, sheet_name)
                    normalized_references: list[tuple[str, str]] = []
                    for reference in references:
                        if reference not in normalized_cache:
                            parsed = _split_formula_cell_id(reference)
                            resolved = None
                            if parsed is not None:
                                ref_sheet, coordinate = parsed
                                resolved_sheet = canonical_sheets.get(ref_sheet.casefold(), ref_sheet)
                                resolved = _cell_key(resolved_sheet, coordinate)
                            if len(normalized_cache) >= 65536:
                                normalized_cache.clear()
                            normalized_cache[reference] = resolved
                        normalized = normalized_cache[reference]
                        if normalized is None:
                            continue
                        normalized_references.append(normalized)
                    formulas[key] = _FormulaRecord(
                        sheet=sheet_name,
                        coordinate=cell.coordinate,
                        formula=cell.formula,
                        references=tuple(dict.fromkeys(normalized_references)),
                        unresolved=tuple(dict.fromkeys(str(item) for item in unresolved)),
                    )

        reverse: dict[tuple[str, str], list[tuple[str, str]]] = defaultdict(list)
        for source, record in formulas.items():
            for target in record.references:
                reverse[target].append(source)
        dependents = {
            key: tuple(dict.fromkeys(values)) for key, values in reverse.items()
        }
        formula_edges = {
            source: tuple(target for target in record.references if target in formulas)
            for source, record in formulas.items()
        }
        index = _FormulaIndex(
            signature=signature,
            sheet_names=tuple(sheet_names),
            formulas=formulas,
            dependents=dependents,
            cycles=_cyclic_components(formula_edges),
            iterative_calculation_enabled=_iterative_calculation_enabled(workbook_path),
        )
        self._formula_indexes[cache_key] = index
        if _read_workbook_identity(workbook_path).signature != signature:
            self._formula_indexes.pop(cache_key, None)
            raise RuntimeError("workbook_changed_during_formula_index")
        self._content_formula_indexes[signature[-1]] = index
        while len(self._content_formula_indexes) > 32:
            self._content_formula_indexes.popitem(last=False)
        return index

    def _formula_cache_index(
        self,
        path: str | Path,
        *,
        signature: tuple[int, int, int, int, str] | None = None,
    ) -> _FormulaCacheIndex:
        """Build one bounded-per-file index of saved formula cache values.

        This path is used only for small workbooks.  The streaming reader
        already exposes formula/cache pairs for large workbooks, so a second
        full materialization is intentionally avoided there.
        """

        workbook_path = self._validated_path(path)
        signature = signature or _read_workbook_identity(workbook_path).signature
        cache_key = str(workbook_path).casefold()
        cached = self._formula_cache_indexes.get(cache_key)
        if cached is not None and cached.signature == signature:
            return cached

        cells: dict[tuple[str, str], _FormulaCacheRecord] = {}
        with StreamingWorkbook(workbook_path) as workbook:
            for sheet_name in workbook.sheet_names:
                for cell in workbook.iter_cells(sheet_name):
                    if cell.formula is None:
                        continue
                    cells[_cell_key(sheet_name, cell.coordinate)] = _FormulaCacheRecord(
                        value=cell.value,
                        present=bool(cell.formula_cache_present),
                        value_present=bool(cell.formula_cache_value_present),
                        data_type=str(cell.data_type or ""),
                        formula=str(cell.formula),
                    )
        index = _FormulaCacheIndex(signature=signature, cells=cells)
        self._formula_cache_indexes[cache_key] = index
        return index

    def compare_formula_topology(
        self,
        before_path: str | Path,
        after_path: str | Path,
    ) -> dict[str, Any]:
        """Compare static formula cycles without interpreting business intent.

        A cycle is considered newly introduced only when its candidate strongly
        connected component contains at least one cell that was not cyclic in
        the source workbook.  Existing circular models therefore remain
        nonblocking.  A new cycle is a deterministic blocker when the source
        workbook was acyclic, or when the candidate explicitly has iterative
        calculation disabled.  This preserves an existing iterative-model
        regime without letting a stale ``iterate=1`` flag silently turn an
        acyclic workbook into a circular model.
        """

        before = self._validated_path(before_path)
        after = self._validated_path(after_path)
        try:
            before_index = self._formula_index(before)
            after_index = self._formula_index(after)
        except Exception as exc:
            detail = str(exc)
            for path in (before, after):
                detail = detail.replace(str(path), path.name)
            return {
                "schema_version": "dataflow.processing.formula_topology_delta.v1",
                "applicable": False,
                "reason": (
                    "formula_topology_comparison_failed:"
                    f"{type(exc).__name__}:{detail[:240]}"
                ),
                "authority": "unknown_due_to_inspection_failure",
            }

        before_cycle_cells = {
            cell for component in before_index.cycles for cell in component
        }
        after_cycle_cells = {
            cell for component in after_index.cycles for cell in component
        }
        new_components = [
            component
            for component in after_index.cycles
            if not set(component).issubset(before_cycle_cells)
        ]
        new_cycle_cells = {
            cell for component in new_components for cell in component
        }
        resolved_cycle_cells = before_cycle_cells - after_cycle_cells
        source_was_acyclic = not before_index.cycles
        hard_blocking = bool(
            new_components
            and (
                source_was_acyclic
                or after_index.iterative_calculation_enabled is False
            )
        )

        component_cell_limit = 40

        def public_component(
            component: tuple[tuple[str, str], ...],
        ) -> list[str]:
            return [
                _display_key(after_index.sheet_names, cell)
                for cell in component[:component_cell_limit]
            ]

        component_limit = 16
        cell_limit = 120
        return {
            "schema_version": "dataflow.processing.formula_topology_delta.v1",
            "applicable": True,
            "source_formula_count": len(before_index.formulas),
            "candidate_formula_count": len(after_index.formulas),
            "source_unresolved_reference_count": sum(
                len(record.unresolved) for record in before_index.formulas.values()
            ),
            "candidate_unresolved_reference_count": sum(
                len(record.unresolved) for record in after_index.formulas.values()
            ),
            "source_cycle_count": len(before_index.cycles),
            "source_was_acyclic": source_was_acyclic,
            "candidate_cycle_count": len(after_index.cycles),
            "new_cycle_count": len(new_components),
            "new_cycle_cell_count": len(new_cycle_cells),
            "new_cycle_components": [
                public_component(component)
                for component in new_components[:component_limit]
            ],
            "new_cycle_components_truncated": len(new_components) > component_limit,
            "new_cycle_component_cells_truncated": any(
                len(component) > component_cell_limit for component in new_components
            ),
            "resolved_cycle_cells": [
                _display_key(before_index.sheet_names, cell)
                for cell in sorted(resolved_cycle_cells)[:cell_limit]
            ],
            "resolved_cycle_cells_truncated": len(resolved_cycle_cells) > cell_limit,
            "source_iterative_calculation_enabled": (
                before_index.iterative_calculation_enabled
            ),
            "candidate_iterative_calculation_enabled": (
                after_index.iterative_calculation_enabled
            ),
            "iteration_setting_changed": (
                before_index.iterative_calculation_enabled
                != after_index.iterative_calculation_enabled
            ),
            "hard_blocking_new_cycles": hard_blocking,
            "policy": (
                "new static cycles are blocking when the source workbook was acyclic "
                "or candidate iterative calculation is explicitly disabled; preserved "
                "source cycles, unresolved references, and unknown inspection state are "
                "never promoted to blockers"
            ),
            "authority": (
                "exact source/candidate formula text, static A1-reference topology, and "
                "OOXML calculation settings only; no business-correctness judgment"
            ),
        }

    def inspect_cells(
        self,
        path: str | Path,
        cells: Iterable[Any],
        *,
        context_radius: int = 1,
        include_dependencies: bool = True,
        include_reference_facts: bool = False,
        prefer_streaming: bool = False,
    ) -> dict[str, Any]:
        """Read exact facts from one coherent workbook version.

        The cache/index and the object-model reader are separate readers, so a
        path replacement between them could otherwise produce a plausible but
        mixed response.  Capture one internal content identity, retry once on
        a change, and return no facts when the file keeps changing.
        """

        if type(prefer_streaming) is not bool:
            raise ValueError('prefer_streaming must be boolean')
        workbook_path = self._validated_path(path)
        cell_requests = list(cells)
        last_result: dict[str, Any] | None = None
        for attempt in range(2):
            start_identity = _read_workbook_identity(workbook_path)
            result = self._inspect_cells_once(
                workbook_path,
                cell_requests,
                context_radius=context_radius,
                include_dependencies=include_dependencies,
                include_reference_facts=include_reference_facts,
                prefer_streaming=prefer_streaming,
                _version_signature=start_identity.signature,
            )
            last_result = result
            end_identity = _read_workbook_identity(workbook_path)
            if start_identity.signature == end_identity.signature:
                result["version_status"] = "stable"
                result["version_check_attempts"] = attempt + 1
                return result

        # Do not expose any facts from the last, potentially mixed read.  The
        # caller can safely issue the same exact query again after the writer
        # has finished; this is intentionally not a business-correctness or
        # candidate rejection decision.
        assert last_result is not None
        last_result["cells"] = []
        last_result["missing"] = []
        if "reference_facts" in last_result:
            last_result["reference_facts"] = []
            last_result["unresolved_formula_references"] = []
        last_result["version_status"] = "version_changed"
        last_result["version_check_attempts"] = 2
        last_result["message"] = (
            "workbook changed during read; no mixed facts returned; retry the exact query"
        )
        return last_result

    def _inspect_cells_once(
        self,
        path: str | Path,
        cells: Iterable[Any],
        *,
        context_radius: int = 1,
        include_dependencies: bool = True,
        include_reference_facts: bool = False,
        prefer_streaming: bool = False,
        _version_signature: tuple[int, int, int, int, str] | None = None,
    ) -> dict[str, Any]:
        workbook_path = self._validated_path(path)
        requests = list(cells)
        if not requests or len(requests) > _MAX_CELL_REQUESTS:
            raise ValueError(f"cells must contain between 1 and {_MAX_CELL_REQUESTS} exact cells")
        radius = max(0, min(int(context_radius), _MAX_CONTEXT_RADIUS))
        parsed = [_normalize_cell_request(item) for item in requests]
        invalid = [requests[index] for index, item in enumerate(parsed) if item is None]
        valid = [item for item in parsed if item is not None]
        if not valid:
            raise ValueError("no valid exact Sheet!A1 cells were supplied")

        # Value/formula-only readback can use the established streaming reader
        # even for a small package, avoiding full-book model/cache construction.
        # Detailed style requests retain the existing default reader policy.
        large_workbook = prefer_streaming or is_large_workbook_package(workbook_path)
        formula_cache = (
            None
            if large_workbook
            else self._formula_cache_index(workbook_path, signature=_version_signature)
        )
        if large_workbook:
            facts, missing = self._inspect_streaming(workbook_path, valid, radius=radius)
            reader = "streaming_ooxml"
        else:
            facts, missing = self._inspect_openpyxl(
                workbook_path,
                valid,
                radius=radius,
                formula_cache=formula_cache,
            )
            reader = "openpyxl"

        index = None
        if include_dependencies:
            index = self._formula_index(workbook_path, signature=_version_signature)
            for fact in facts:
                key = _cell_key(str(fact["sheet"]), str(fact["cell"]))
                record = index.formulas.get(key)
                fact["direct_precedents"] = [
                    _public_cell_id(_sheet_case(index.sheet_names, ref[0]), ref[1])
                    for ref in (record.references if record else ())
                ]
                fact["direct_dependents"] = [
                    _public_cell_id(_sheet_case(index.sheet_names, ref[0]), ref[1])
                    for ref in index.dependents.get(key, ())
                ]
                fact["unresolved_formula_references"] = list(record.unresolved if record else ())

        reference_facts: list[dict[str, Any]] = []
        reference_facts_truncated = False
        unresolved_reference_roots: list[dict[str, Any]] = []
        if include_reference_facts:
            if index is None:
                index = self._formula_index(workbook_path, signature=_version_signature)
            # Keep each root's direct references in source order, then take a
            # round-robin prefix.  A root with a large range must not consume
            # the complete 32-cell budget before later requested roots are
            # represented.
            references_by_root: list[list[tuple[str, str]]] = []
            reference_roots: list[tuple[str, str]] = []
            seen_roots: set[tuple[str, str]] = set()
            roots_by_reference: dict[tuple[str, str], list[str]] = defaultdict(list)
            for fact in facts:
                key = _cell_key(str(fact["sheet"]), str(fact["cell"]))
                record = index.formulas.get(key)
                if record is None:
                    continue
                root_id = _public_cell_id(str(fact["sheet"]), str(fact["cell"]))
                if record.unresolved:
                    unresolved_reference_roots.append(
                        {"cell": root_id, "references": list(record.unresolved)}
                    )
                root_references: list[tuple[str, str]] = []
                for reference in record.references:
                    if root_id not in roots_by_reference[reference]:
                        roots_by_reference[reference].append(root_id)
                    if reference not in root_references:
                        root_references.append(reference)
                if root_references:
                    references_by_root.append(root_references)
            collection_limit = _MAX_REFERENCE_FACTS + 1
            for offset in range(max((len(item) for item in references_by_root), default=0)):
                for root_references in references_by_root:
                    if offset >= len(root_references):
                        continue
                    reference = root_references[offset]
                    if reference in seen_roots:
                        continue
                    seen_roots.add(reference)
                    reference_roots.append(reference)
                    if len(reference_roots) >= collection_limit:
                        break
                if len(reference_roots) >= collection_limit:
                    break
            if len(reference_roots) > _MAX_REFERENCE_FACTS:
                reference_facts_truncated = True
                reference_roots = reference_roots[:_MAX_REFERENCE_FACTS]
            reference_facts = self._inspect_reference_facts(
                workbook_path,
                index,
                reference_roots,
                roots_by_reference=roots_by_reference,
                formula_cache=formula_cache,
            )

        version_signature = _version_signature or _read_workbook_identity(workbook_path).signature
        self._overlay_calculated_facts(workbook_path, [*facts, *reference_facts], version_signature)
        result = {
            "path": workbook_path.name,
            "cells": facts,
            "cell_fact_schema_version": CONTRACT_SCHEMA_VERSION,
            "missing": missing,
            "invalid_requests": invalid,
            "reader": reader,
            "context_radius": radius,
            "authority": (
                "exact workbook cell, style, local-neighborhood, and static-reference facts; "
                "no target inference or business-correctness judgment"
            ),
        }
        if include_reference_facts:
            result["reference_facts"] = reference_facts
            result["reference_facts_truncated"] = reference_facts_truncated
            result["unresolved_formula_references"] = unresolved_reference_roots
            result["reference_fact_budget"] = {
                "max_unique_source_cells": _MAX_REFERENCE_FACTS,
                "per_source_nearby_text": _MAX_NEARBY_TEXT,
            }
        return result

    def trace_dependencies(
        self,
        path: str | Path,
        cells: Iterable[Any],
        *,
        direction: str = "both",
        max_depth: int = 3,
        max_nodes: int = 80,
    ) -> dict[str, Any]:
        workbook_path = self._validated_path(path)
        mode = str(direction or "both").strip().casefold()
        if mode not in {"precedents", "dependents", "both"}:
            raise ValueError("direction must be precedents, dependents, or both")
        depth_limit = max(0, min(int(max_depth), 12))
        node_limit = max(1, min(int(max_nodes), 300))
        index = self._formula_index(workbook_path)
        roots: list[tuple[str, str]] = []
        unresolved_roots: list[Any] = []
        for item in list(cells)[:_MAX_CELL_REQUESTS]:
            parsed = _normalize_cell_request(item)
            if parsed is None:
                unresolved_roots.append(item)
                continue
            sheet, coordinate = parsed
            resolved, _resolution = _resolve_sheet_name(index.sheet_names, sheet)
            if resolved is None:
                unresolved_roots.append(item)
                continue
            roots.append(_cell_key(resolved, coordinate))
        if not roots:
            raise ValueError("no trace root resolved to an exact workbook cell")

        queue: deque[tuple[tuple[str, str], int]] = deque((root, 0) for root in roots)
        visited: dict[tuple[str, str], int] = {}
        edges: list[dict[str, Any]] = []
        seen_edges: set[tuple[tuple[str, str], tuple[str, str]]] = set()
        frontier: list[tuple[str, str]] = []
        while queue:
            node, depth = queue.popleft()
            if node in visited:
                continue
            if len(visited) >= node_limit:
                frontier.append(node)
                frontier.extend(item[0] for item in queue)
                break
            visited[node] = depth
            if depth >= depth_limit:
                continue
            neighbors: list[tuple[tuple[str, str], str]] = []
            if mode in {"precedents", "both"}:
                record = index.formulas.get(node)
                neighbors.extend((item, "precedent") for item in (record.references if record else ()))
            if mode in {"dependents", "both"}:
                neighbors.extend((item, "dependent") for item in index.dependents.get(node, ()))
            for target, relation in neighbors:
                edge_key = (node, target)
                if edge_key not in seen_edges:
                    seen_edges.add(edge_key)
                    edges.append(
                        {
                            "from": _display_key(index.sheet_names, node),
                            "to": _display_key(index.sheet_names, target),
                            "relation": relation,
                        }
                    )
                if target not in visited:
                    queue.append((target, depth + 1))

        snapshot_requests = [
            (_sheet_case(index.sheet_names, key[0]), key[1]) for key in visited
        ]
        if is_large_workbook_package(workbook_path):
            snapshot_facts, _missing = self._inspect_streaming(
                workbook_path,
                snapshot_requests,
                radius=0,
            )
        else:
            snapshot_facts, _missing = self._inspect_openpyxl(
                workbook_path,
                snapshot_requests,
                radius=0,
            )
        nodes = []
        for fact in snapshot_facts:
            nodes.append(
                {
                    key: fact.get(key)
                    for key in (
                        "sheet",
                        "cell",
                        "value",
                        "formula",
                        "style_id",
                        "number_format",
                    )
                }
                | {"depth": visited.get(_cell_key(str(fact["sheet"]), str(fact["cell"])), 0)}
            )
        visited_keys = set(visited)
        cycles = [
            [_display_key(index.sheet_names, key) for key in component]
            for component in index.cycles
            if any(key in visited_keys for key in component)
        ]
        unresolved = [
            {
                "cell": _display_key(index.sheet_names, key),
                "references": list(record.unresolved),
            }
            for key, record in index.formulas.items()
            if key in visited_keys and record.unresolved
        ]
        return {
            "path": workbook_path.name,
            "roots": [_display_key(index.sheet_names, key) for key in roots],
            "direction": mode,
            "nodes": nodes,
            "edges": edges,
            "cycles": cycles,
            "unresolved_references": unresolved,
            "unresolved_roots": unresolved_roots,
            "truncated": bool(frontier),
            "frontier": [_display_key(index.sheet_names, key) for key in dict.fromkeys(frontier)][:40],
            "max_depth": depth_limit,
            "max_nodes": node_limit,
            "recalculation_status": "not_evaluated_static_dependencies_only",
            "authority": (
                "static Excel reference topology only; named ranges, structured references, dynamic arrays, "
                "and external links are reported unresolved rather than guessed"
            ),
        }

    def compare_cells(
        self,
        before_path: str | Path,
        after_path: str | Path,
        cells: Iterable[Any],
    ) -> dict[str, Any]:
        cell_requests = list(cells)
        before = self.inspect_cells(
            before_path,
            cell_requests,
            context_radius=0,
            include_dependencies=True,
        )
        after = self.inspect_cells(
            after_path,
            cell_requests,
            context_radius=0,
            include_dependencies=True,
        )
        before_by_cell = {
            _cell_key(str(item["sheet"]), str(item["cell"])): item for item in before["cells"]
        }
        after_by_cell = {
            _cell_key(str(item["sheet"]), str(item["cell"])): item for item in after["cells"]
        }
        comparisons = []
        for key in dict.fromkeys([*before_by_cell, *after_by_cell]):
            old = before_by_cell.get(key, {})
            new = after_by_cell.get(key, {})
            changed_fields = [
                field
                for field in (
                    "value",
                    "formula",
                    "calculated_value",
                    "calculation_status",
                    "style_id",
                    "number_format",
                )
                if old.get(field) != new.get(field)
            ]
            before_view = {
                field: old.get(field)
                for field in ("value", "formula", "style_id", "number_format")
            }
            after_view = {
                field: new.get(field)
                for field in ("value", "formula", "style_id", "number_format")
            }
            # Keep the legacy before/after fields intact and add calculation
            # evidence only when a reader actually observed it.  A missing
            # cache therefore remains distinguishable from a cached blank.
            for view, fact in ((before_view, old), (after_view, new)):
                for field in ("calculated_value", "calculation_status"):
                    if field in fact:
                        view[field] = fact[field]
            comparisons.append(
                {
                    "cell": _public_cell_id(str(new.get("sheet") or old.get("sheet") or key[0]), key[1]),
                    "changed_fields": changed_fields,
                    "before": before_view,
                    "after": after_view,
                    "after_direct_precedents": list(new.get("direct_precedents") or []),
                    "after_direct_dependents": list(new.get("direct_dependents") or []),
                    "unresolved_formula_references": list(new.get("unresolved_formula_references") or []),
                }
            )
        return {
            "watched_cells": comparisons,
            "calculation_propagation": (
                "static dependents are reported; recalculated downstream values require the separate Excel "
                "recalculation receipt and are never inferred here"
            ),
            "authority": "exact before/after cell facts plus static dependency topology",
        }

    def review_cells(self, path, cells, *, baseline_path, calculated=False):
        """Opt-in local formula/label/source facts, never a semantic verdict.

        Reuse the streaming reference-fact reader and the static formula parser.
        Parse only selected formulas; no full-book formula index, dependents,
        inferred targets, arithmetic evaluation or automatic business checks.
        """
        if type(calculated) is not bool:raise ValueError('calculated must be boolean')
        requests=list(cells)
        if not 1 <= len(requests) <= _MAX_CELL_REQUESTS:
            raise ValueError('review requires 1..32 exact cells')
        parsed=[_normalize_cell_request(c) for c in requests]
        if any(c is None for c in parsed):raise ValueError('review requires exact sheet/cell identities')
        current=self._validated_path(path);baseline=self._validated_path(baseline_path)
        identities={p:_read_workbook_identity(p) for p in {current,baseline}}
        roots=list(dict.fromkeys(_cell_key(s,c) for s,c in parsed))
        def read(p,keys,links=None):
            return self._inspect_reference_facts_streaming(p,None,keys,links or {},
                left_limit=_MAX_NEAREST_SCAN,include_formula_labels=True)
        after=read(current,roots);before=read(baseline,roots)
        before_by_key={_cell_key(f['sheet'],f['cell']):f for f in before}
        references_by_root=[];root_links={};unresolved={};label_links={}
        # Round-robin source selection preserves coverage among selected roots.
        for fact in after:
            name=_public_cell_id(fact['sheet'],fact['cell']);refs=[];unknown=[]
            if fact.get('formula'):
                found,unknown=_formula_references(fact['formula'],fact['sheet'])
                refs=[_cell_key(*p) for x in found if (p:=_split_formula_cell_id(x)) is not None]
                refs=list(dict.fromkeys(refs))
            root_links[name]=refs;unresolved[name]=unknown
            labels=[]
            for label in fact.get('nearby_text',[]):
                if label.get('formula'):
                    found,_=_formula_references(label['formula'],fact['sheet'])
                    if len(found)==1 and (p:=_split_formula_cell_id(found[0])) is not None:
                        key=_cell_key(*p);labels.append(key)
                        label_links[(fact['sheet'],label['cell'])]=key
            # Context formula labels take their fair place alongside sources;
            # this is one-hop observed evidence, not expression evaluation.
            references_by_root.append(list(dict.fromkeys(refs+labels)))
        selected=[];seen=set()
        for offset in range(max((len(x) for x in references_by_root),default=0)):
            for refs in references_by_root:
                if offset<len(refs) and refs[offset] not in seen:
                    seen.add(refs[offset]);selected.append(refs[offset])
                    if len(selected)==_MAX_REFERENCE_FACTS:break
            if len(selected)==_MAX_REFERENCE_FACTS:break
        source_facts=read(current,selected) if selected else []
        def compact(fact, *, labels=True, source_links=True):
            status=fact.get('status')
            value=fact.get('storage',{}).get('raw_value',fact.get('value')) if isinstance(fact.get('storage'),dict) else fact.get('value')
            formula=fact.get('formula')
            # An absent OOXML cell on an existing sheet is a known literal
            # blank, not an unknown formula result or a missing worksheet.
            if fact.get('reason')=='cell_not_instantiated':status='observed_blank'
            view={'cell':_public_cell_id(fact['sheet'],fact['cell']),'status':status,
                'value':value if formula is None else fact.get('calculated_value'),
                'formula':formula,'cache_status':fact.get('calculation_status','constant' if status=='observed_blank' else 'unavailable')}
            if fact.get('reason') and status!='observed_blank':view['reason']=fact['reason']
            if 'number_format' in fact:view['number_format']=fact['number_format']
            if isinstance(fact.get('storage'),dict) and 'date_system' in fact['storage']:
                view['date_system']=fact['storage']['date_system']
            if labels:
                view['label_candidates']=[]
                for label in fact.get('nearby_text',[]):
                    item={'cell':_public_cell_id(fact['sheet'],label['cell']),
                        'relation':label['relation'],'value':label.get('observed_value') if 'formula' in label else label.get('text'),
                        **{k:label[k] for k in ('formula','cache_status','merged_range','anchor_cell','text_truncated') if k in label}}
                    key=label_links.get((fact['sheet'],label['cell']))
                    if key is not None and source_links:item['source_cell']=_public_cell_id(key[0],key[1])
                    view['label_candidates'].append(item)
                view['label_candidates_truncated']=fact.get('nearby_text_truncated',False)
            return view
        records=[]
        for fact in after:
            name=_public_cell_id(fact['sheet'],fact['cell']);refs=root_links[name]
            old=before_by_key[_cell_key(fact['sheet'],fact['cell'])]
            records.append({'cell':name,'before':compact(old,source_links=False),'after':compact(fact),
                'formula_changed':old.get('formula')!=fact.get('formula'),
                'direct_precedents':[_public_cell_id(s,c) for s,c in refs[:_MAX_REFERENCE_FACTS]],
                'direct_precedents_total':len(refs),'direct_precedents_truncated':len(refs)>_MAX_REFERENCE_FACTS,
                'unresolved_formula_references':unresolved[name]})
        if any(_read_workbook_identity(p).signature!=v.signature for p,v in identities.items()):
            return {'status':'unavailable','reason':'version_changed','records':[],'sources':[]}
        return {'status':'available','schema':'local_formula_review_v1',
            'workbook_sha256':identities[current].signature[-1],
            'baseline_sha256':identities[baseline].signature[-1],
            'value_source':'calculated_copy' if calculated else 'saved_values_cache_unverified',
            'records':records,'sources':[compact(f) for f in source_facts],
            'sources_truncated':len(set(x for refs in references_by_root for x in refs))>len(selected),
            'limits':{'selected_cells':32,'source_cells':32,'label_candidates_per_cell':_MAX_NEARBY_TEXT,
                'label_scan_left':_MAX_NEAREST_SCAN,'label_scan_above':_NEARBY_TEXT_ABOVE,
                'dependencies':'Supported static A1 references; no dynamic/name/external evaluation',
                'labels':'Nearby candidates, not asserted row meaning; formula labels retain expression/cache and one-hop source when available'},
            'correctness_verified':False}

    def inspect_objects(
        self,
        path: str | Path,
        *,
        kind: str = "directory",
        sheet: str = "",
        object_id: str = "",
        object_name: str = "",
        fields: Iterable[Any] = (),
        offset: int = 0,
        limit: int = 20,
        property_offset: int = 0,
        property_limit: int = 20,
        version_bound_to: str = "input",
        include_state: bool = False,
    ) -> dict[str, Any]:
        """Read bounded workbook object state from one saved artifact.

        The method shares this store's path/version cache with cell and
        dependency reads.  Object records are observations only: unsupported
        Excel features are labelled as such, and a missing field is never
        silently converted to an empty value.
        """

        workbook_path = self._validated_path(path)
        request = WorkbookReadRequest(
            kind=kind,
            sheet=sheet,
            object_id=object_id,
            object_name=object_name,
            fields=tuple(str(item) for item in fields or ()),
            offset=offset,
            limit=limit,
            property_offset=property_offset,
            property_limit=property_limit,
        ).bounded()
        if request.kind not in SUPPORTED_OBJECT_KINDS:
            return WorkbookState(
                status="unsupported",
                source="saved_ooxml",
                version_bound_to=str(version_bound_to or "input"),
                kind=request.kind,
                supported_kinds=SUPPORTED_OBJECT_KINDS,
                message="unknown object kind; choose a supported kind",
            ).to_dict()
        stat = workbook_path.stat()
        cache_key = (
            str(workbook_path).casefold(),
            int(stat.st_size),
            int(stat.st_mtime_ns),
            request,
            str(version_bound_to or "input"),
            bool(include_state),
        )
        cached = self._object_states.get(cache_key)
        if cached is not None:
            return copy.deepcopy(cached)

        source = "saved_ooxml"
        try:
            workbook = load_workbook(
                workbook_path,
                data_only=False,
                keep_links=False,
                keep_vba=workbook_path.suffix.casefold() in {".xlsm", ".xltm"},
            )
        except Exception as exc:
            result = WorkbookState(
                status="unavailable",
                source=source,
                version_bound_to=str(version_bound_to or "input"),
                kind=request.kind,
                supported_kinds=SUPPORTED_OBJECT_KINDS,
                message=f"cannot read workbook object state: {type(exc).__name__}",
            ).to_dict()
            self._object_states[cache_key] = result
            return copy.deepcopy(result)

        def _sheet_name(requested: str) -> tuple[str | None, str]:
            if not requested:
                return None, "none"
            return _resolve_sheet_name(workbook.sheetnames, requested)

        selected_sheet, sheet_resolution = _sheet_name(request.sheet)
        if request.sheet and selected_sheet is None:
            sheet_candidates = tuple(
                {
                    "kind": "sheet",
                    "id": f"sheet:{name}",
                    "name": str(name),
                }
                for name in workbook.sheetnames
                if str(name).casefold() == request.sheet.casefold()
            ) if sheet_resolution == "ambiguous" else ()
            result = WorkbookState(
                status="unavailable" if sheet_resolution == "ambiguous" else "absent",
                source=source,
                version_bound_to=str(version_bound_to or "input"),
                kind=request.kind,
                supported_kinds=SUPPORTED_OBJECT_KINDS,
                message=(
                    "sheet name is ambiguous"
                    if sheet_resolution == "ambiguous"
                    else "sheet not found"
                ),
                candidate_identities=sheet_candidates,
            ).to_dict()
            workbook.close()
            self._object_states[cache_key] = result
            return copy.deepcopy(result)

        def _anchor_location(chart: Any) -> str | None:
            try:
                anchor = chart.anchor
                cell = getattr(anchor, "_from", None)
                if cell is not None:
                    return f"{get_column_letter(int(cell.col) + 1)}{int(cell.row) + 1}"
            except Exception:
                return None
            return None

        def _data_source_ref(source: Any) -> dict[str, Any] | None:
            """Return an Excel chart source formula without evaluating it."""

            if source is None:
                return None
            for source_kind in (
                "numRef",
                "strRef",
                "multiLvlStrRef",
                "numLit",
                "strLit",
            ):
                value = getattr(source, source_kind, None)
                if value is None:
                    continue
                formula = getattr(value, "f", None)
                if formula:
                    return {"source_kind": source_kind, "formula": str(formula)}
                # Literal chart data is still a fact, but keep it bounded and
                # do not pretend it is a workbook range.
                points = getattr(value, "pt", None)
                if points:
                    return {
                        "source_kind": source_kind,
                        "literal_point_count": len(points),
                        "literal_points_truncated": len(points) > 50,
                        # c:pt carries c:idx and c:v.  Read both defensively: a bare
                        # attribute access on an openpyxl chart element raises
                        # AttributeError when the element omits the child, which would
                        # fail the whole observation instead of reporting one field.
                        "literal_points": [{'index': getattr(p, 'idx', None),
                                            'value': getattr(p, 'v', None)} for p in points[:50]],
                    }
            return None

        def _chart_series_snapshot(series: Any, raw=None) -> dict[str, Any]:
            title = getattr(series, "tx", None)
            title_ref = _data_source_ref(title)
            literal = getattr(title, 'v', None) if title is not None else None
            if literal is not None:
                title_ref = {'source_kind': 'literal', 'value': str(literal)}
            title_status = 'observed' if title_ref is not None else (
                'absent' if title is None else 'unavailable')
            trends = getattr(series, 'trendline', None)
            trends = [] if trends is None else list(trends) if isinstance(trends, (list, tuple)) else [trends]
            return {
                "index": getattr(series, "idx", None),
                "order": getattr(series, "order", None),
                "title": title_ref,
                "title_status": title_status,
                "category_ref": _data_source_ref(getattr(series, "cat", None)),
                "value_ref": _data_source_ref(getattr(series, "val", None)),
                "x_ref": _data_source_ref(getattr(series, "xVal", None)),
                "y_ref": _data_source_ref(getattr(series, "yVal", None)),
                "bubble_size_ref": _data_source_ref(
                    getattr(series, "bubbleSize", None)
                ),
                **({
                    "data_labels": _chart_labels(getattr(series, 'dLbls', None)),
                    "trendlines": [{
                        'type': t.trendlineType, 'name': t.name, 'order': t.order,
                        'period': t.period, 'forward': t.forward, 'backward': t.backward,
                        'intercept': t.intercept, 'display_equation': t.dispEq,
                        'display_r_squared': t.dispRSqr,
                    } for t in trends[:20]],
                    "trendlines_truncated": len(trends) > 20,
                    "trendline_source": 'saved OOXML' if raw is not None else 'reader fallback; multiplicity unverified',
                    "markers": ('automatic' if getattr(getattr(series, 'marker', None), 'symbol', None) == 'auto'
                                else getattr(getattr(series, 'marker', None), 'symbol', None)),
                    "marker_size": getattr(getattr(series, "marker", None), "size", None),
                    "smooth": getattr(series, "smooth", None),
                } if request.kind == 'chart' else {}),
                **(raw or {}),
            }

        def _chart_labels(labels):
            if labels is None:
                return {'status': 'unspecified', 'note': 'May inherit chart defaults'}
            keys = {'show_value': 'showVal', 'show_category_name': 'showCatName',
                    'show_series_name': 'showSerName', 'show_percentage': 'showPercent',
                    'show_legend_key': 'showLegendKey', 'number_format': 'numFmt',
                    'position': 'dLblPos', 'separator': 'separator'}
            points = getattr(labels, 'dLbl', None) or []
            # A per-point c:dLbl carries c:idx and an optional c:delete.  openpyxl's
            # DataLabel does not implement every child, so a bare ``p.delete`` raises
            # AttributeError and fails the entire observation.  Read defensively and,
            # when the reader cannot prove a field, say so instead of reporting a
            # null that is indistinguishable from "absent in the file".
            overrides = []
            unavailable: set[str] = set()
            for point in points[:40]:
                row = {'index': getattr(point, 'idx', None),
                       'delete': getattr(point, 'delete', None),
                       **{k: getattr(point, v, None) for k, v in keys.items()}}
                for attribute, reported in (('idx', 'index'), ('delete', 'delete')):
                    if row[reported] is None and not hasattr(point, attribute):
                        unavailable.add(reported)
                overrides.append(row)
            payload = {'status': 'definition_observed',
                       **{k: getattr(labels, v, None) for k, v in keys.items()},
                       'point_overrides': overrides,
                       'point_overrides_truncated': len(points) > 40}
            if unavailable:
                payload['point_override_unavailable_fields'] = sorted(unavailable)
                payload['point_override_field_source'] = (
                    'the reader does not expose these DataLabel attributes; a null there '
                    'means unavailable, not absent from the saved workbook')
            return payload

        def _chart_title(title):
            if title is None:
                return None
            return ''.join(node.text or '' for node in title.to_tree().iter()
                           if node.tag.rsplit('}', 1)[-1] == 't') or None

        def _chart_title_source(title):
            if title is None:
                return {'status': 'absent'}
            reference = _data_source_ref(getattr(title, 'tx', None))
            if reference is not None:
                return {'status': 'observed', **reference, 'calculation_status': 'not_evaluated'}
            text = _chart_title(title)
            return {'status': 'observed' if text is not None else 'unavailable',
                    'source_kind': 'rich_text', 'value': text}

        def _chart_axis(axis):
            if axis is None:
                return {'present': False}
            scaling = getattr(axis, 'scaling', None)
            return {
                'present': True,
                'visible': None if axis.delete is None else not axis.delete,
                'title_present': axis.title is not None,
                'title': _chart_title(axis.title),
                'title_source': _chart_title_source(axis.title),
                'minimum': getattr(scaling, 'min', None),
                'maximum': getattr(scaling, 'max', None),
                'reverse_order': (getattr(scaling, 'orientation', None) == 'maxMin'),
                'number_format': getattr(getattr(axis, 'numFmt', None), 'formatCode', None),
            }

        def _filter_column_snapshot(column: Any) -> dict[str, Any]:
            filters = getattr(column, "filters", None)
            custom = getattr(column, "customFilters", None)
            dynamic = getattr(column, "dynamicFilter", None)
            color = getattr(column, "colorFilter", None)
            icon = getattr(column, "iconFilter", None)
            return {
                "col_id": int(getattr(column, "colId", 0) or 0),
                "hidden_button": getattr(column, "hiddenButton", None),
                "show_button": getattr(column, "showButton", None),
                "values": (
                    list(getattr(filters, "filter", []) or [])[:50]
                    if filters is not None
                    else []
                ),
                "values_truncated": bool(
                    filters is not None
                    and len(getattr(filters, "filter", []) or []) > 50
                ),
                "blank": getattr(filters, "blank", None) if filters is not None else None,
                "calendar_type": (
                    getattr(filters, "calendarType", None)
                    if filters is not None
                    else None
                ),
                "custom_filters": [
                    {
                        "operator": getattr(item, "operator", None),
                        "value": getattr(item, "val", None),
                    }
                    for item in list(getattr(custom, "customFilter", []) or [])[:10]
                ],
                "custom_filters_truncated": bool(
                    custom is not None
                    and len(getattr(custom, "customFilter", []) or []) > 10
                ),
                "dynamic_filter": (
                    {
                        "type": getattr(dynamic, "type", None),
                        "val": getattr(dynamic, "val", None),
                        "max_val": getattr(dynamic, "maxVal", None),
                    }
                    if dynamic is not None
                    else None
                ),
                "color_filter": (
                    {
                        "dxf_id": getattr(color, "dxfId", None),
                        "cell_color": getattr(color, "cellColor", None),
                    }
                    if color is not None
                    else None
                ),
                "icon_filter": (
                    {
                        "icon_set": getattr(icon, "iconSet", None),
                        "icon_id": getattr(icon, "iconId", None),
                    }
                    if icon is not None
                    else None
                ),
            }

        def _record(
            object_kind: str,
            object_key: str,
            *,
            object_name: str = "",
            object_sheet: str = "",
            location: str = "",
            **values: Any,
        ) -> dict[str, Any]:
            record: dict[str, Any] = {
                "kind": object_kind,
                "id": object_key,
                "name": object_name or object_key,
            }
            if object_sheet:
                record["sheet"] = object_sheet
            if location:
                record["location"] = location
            record.update(values)
            return record

        records: list[dict[str, Any]] = []
        try:
            if request.kind in {"directory", "workbook"}:
                records.append(
                    _record(
                        "workbook",
                        "workbook",
                        object_name=workbook_path.name,
                        sheet_count=len(workbook.sheetnames),
                        sheet_names=list(workbook.sheetnames),
                        active_sheet=(
                            workbook.active.title if workbook.sheetnames else ""
                        ),
                        defined_name_count=len(workbook.defined_names),
                    )
                )
            if request.kind in {"directory", "sheet", "layout"}:
                for ws in workbook.worksheets:
                    if selected_sheet and ws.title != selected_sheet:
                        continue
                    merged = [str(value) for value in ws.merged_cells.ranges]
                    records.append(
                        _record(
                            "sheet" if request.kind != "layout" else "layout",
                            f"{ws.title}!sheet",
                            object_name=ws.title,
                            object_sheet=ws.title,
                            state=str(ws.sheet_state),
                            dimension=str(ws.calculate_dimension()),
                            used_range=str(ws.calculate_dimension()),
                            freeze_panes=(
                                str(ws.freeze_panes)
                                if ws.freeze_panes is not None
                                else None
                            ),
                            merged_ranges=merged,
                            row_dimension_count=len(ws.row_dimensions),
                            column_dimension_count=len(ws.column_dimensions),
                        )
                    )
            for ws in workbook.worksheets:
                if selected_sheet and ws.title != selected_sheet:
                    continue
                if request.kind in {"directory", "filter"}:
                    auto_filter = ws.auto_filter
                    if auto_filter is not None and auto_filter.ref:
                        filter_columns = []
                        for column in getattr(auto_filter, "filterColumn", []) or []:
                            filter_columns.append(_filter_column_snapshot(column))
                        records.append(
                            _record(
                                "filter",
                                f"{ws.title}!autofilter",
                                object_name="autofilter",
                                object_sheet=ws.title,
                                location=str(auto_filter.ref),
                                ref=str(auto_filter.ref),
                                filter_column_count=len(filter_columns),
                                filter_columns=filter_columns,
                                sort_state=(
                                    {
                                        "ref": getattr(
                                            getattr(auto_filter, "sortState", None),
                                            "ref",
                                            None,
                                        ),
                                        "column_sort": getattr(
                                            getattr(auto_filter, "sortState", None),
                                            "columnSort",
                                            None,
                                        ),
                                        "sort_conditions": [
                                            {
                                                "ref": getattr(item, "ref", None),
                                                "descending": getattr(
                                                    item, "descending", None
                                                ),
                                            }
                                            for item in list(
                                                getattr(
                                                    getattr(auto_filter, "sortState", None),
                                                    "sortCondition",
                                                    [],
                                                )
                                                or []
                                            )[:20]
                                        ],
                                    }
                                    if getattr(auto_filter, "sortState", None) is not None
                                    else None
                                ),
                            )
                        )
                if request.kind in {"directory", "chart"}:
                    charts = list(getattr(ws, '_charts', []) or [])
                    raw_charts, raw_error = [], None
                    if request.kind == 'chart':
                        try:
                            raw_charts = _raw_chart_definitions(workbook_path, ws.title)
                            if len(raw_charts) != len(charts):
                                raw_charts = []
                                raw_error = 'Chart count differs from package; raw appearance not associated'
                        except Exception as exc:
                            raw_error = f'{type(exc).__name__}: {exc}'[:240]
                    for index, chart in enumerate(charts, start=1):
                        raw = raw_charts[index - 1] if raw_charts else {}
                        raw_series = raw.get('series', [])
                        chart_raw_error = raw_error
                        if len(raw_series) != len(chart.ser):
                            raw_series = []
                            if raw:
                                chart_raw_error = 'Series count differs from package; raw appearance not associated'
                        properties = {}
                        if request.kind == 'chart':
                            properties = {
                                'native_name': raw.get('native_name'),
                                'appearance_read_error': chart_raw_error,
                                'title': _chart_title(getattr(chart, 'title', None)),
                                'title_source': _chart_title_source(getattr(chart, 'title', None)),
                                'legend': getattr(chart, 'legend', None) is not None,
                                'legend_position': {'b': 'bottom', 't': 'top', 'l': 'left',
                                                    'r': 'right', 'tr': 'corner'}.get(
                                    getattr(getattr(chart, 'legend', None), 'position', None)),
                                'x_axis': _chart_axis(getattr(chart, 'x_axis', None)),
                                'y_axis': _chart_axis(getattr(chart, 'y_axis', None)),
                                'scatter_style': getattr(chart, 'scatterStyle', None),
                                'grouping': getattr(chart, 'grouping', None),
                                'direction': getattr(chart, 'barDir', None),
                                'data_labels': _chart_labels(getattr(chart, 'dLbls', None)),
                                'property_authority': 'saved OOXML definition; absent defaults are not live Excel measurements',
                            }
                        native_name = str(raw.get('native_name') or '').strip()
                        # Excel's saved drawing name is the same identity used
                        # by the live ChartObject API.  Keep the old ordinal as
                        # an explicit compatibility alias, never as the name
                        # of a saved chart when a native name is available.
                        chart_id = (
                            f"{ws.title}!chart:{native_name}"
                            if native_name
                            else f"{ws.title}!chart_{index}"
                        )
                        records.append(
                            _record(
                                "chart",
                                chart_id,
                                object_name=native_name or f"chart_{index}",
                                object_sheet=ws.title,
                                location=_anchor_location(chart) or "",
                                legacy_id=f"{ws.title}!chart_{index}",
                                legacy_name=f"chart_{index}",
                                chart_type=type(chart).__name__,
                                series_count=len(getattr(chart, "ser", []) or []),
                                series=[
                                    _chart_series_snapshot(series, raw_series[i] if raw_series else None)
                                    for i, series in enumerate(list(getattr(chart, "ser", []) or []))
                                ],
                                title_present=getattr(chart, "title", None) is not None,
                                **properties,
                            )
                        )
                if request.kind in {"directory", "pivot"}:
                    for index, pivot in enumerate(getattr(ws, "_pivots", []) or [], start=1):
                        pivot_id = f"{ws.title}!pivot_{index}"
                        cache = getattr(pivot, "cache", None)
                        cache_fields = list(getattr(cache, "cacheFields", []) or [])
                        pivot_source = getattr(cache, "cacheSource", None)
                        worksheet_source = getattr(pivot_source, "worksheetSource", None)

                        def pivot_field(number):
                            # -2 is Excel's values pseudo-field, not a cache column.
                            if number == -2:
                                return {"index": number, "kind": "values"}
                            if isinstance(number, int) and 0 <= number < len(cache_fields):
                                return {"index": number, "name": cache_fields[number].name}
                            return {"index": number, "status": "unresolved"}

                        records.append(
                            _record(
                                "pivot",
                                pivot_id,
                                object_name=str(getattr(pivot, "name", None) or f"pivot_{index}"),
                                object_sheet=ws.title,
                                location=str(getattr(getattr(pivot, "location", None), "ref", "") or ""),
                                source={
                                    "type": getattr(pivot_source, "type", None),
                                    "sheet": getattr(worksheet_source, "sheet", None),
                                    "ref": getattr(worksheet_source, "ref", None),
                                    "name": getattr(worksheet_source, "name", None),
                                    "connection_id": getattr(pivot_source, "connectionId", None),
                                },
                                row_fields=[pivot_field(v.x) for v in (pivot.rowFields or [])],
                                column_fields=[pivot_field(v.x) for v in (pivot.colFields or [])],
                                page_fields=[pivot_field(v.fld) for v in (pivot.pageFields or [])],
                                data_fields=[{
                                    **pivot_field(v.fld), "caption": v.name,
                                    "aggregate": v.subtotal, "show_as": v.showDataAs,
                                    "base_field": v.baseField, "base_item": v.baseItem,
                                } for v in (pivot.dataFields or [])],
                                refresh_on_load=getattr(cache, "refreshOnLoad", None),
                                calculation_status="not_evaluated",
                                inspection_status="definition_observed",
                                limitation="Saved definition only; cache contents, external data and refresh results are not evaluated",
                            )
                        )
                if request.kind in {"directory", "conditional_formatting"}:
                    rules_by_range = getattr(ws.conditional_formatting, "_cf_rules", {})
                    for index, (cf, rules) in enumerate(rules_by_range.items(), start=1):
                        cf_id = f"{ws.title}!conditional_formatting_{index}"
                        records.append(
                            _record(
                                "conditional_formatting",
                                cf_id,
                                object_name=f"conditional_formatting_{index}",
                                object_sheet=ws.title,
                                location=str(getattr(cf, "sqref", "")),
                                ranges=str(getattr(cf, "sqref", "")),
                                rule_count=len(rules or []),
                                rules=[
                                    {
                                        "type": str(getattr(rule, "type", "")),
                                        "priority": getattr(rule, "priority", None),
                                        "stop_if_true": getattr(rule, "stopIfTrue", None),
                                        "style_status": ("observed" if rule.dxf is not None else
                                                         "unresolved" if rule.dxfId is not None else "not_present"),
                                        "differential_style": (
                                            ElementTree.tostring(rule.dxf.to_tree(), encoding="unicode")
                                            if rule.dxf is not None else None
                                        ),
                                        "operator": getattr(rule, "operator", None),
                                         "formula": [
                                             str(value)
                                             for value in list(getattr(rule, "formula", []) or [])
                                         ],
                                    }
                                    for rule in list(rules or [])
                                ],
                            )
                        )
                if request.kind in {"directory", "table"}:
                    # openpyxl's TableList.items() exposes ``(name, ref)``
                    # pairs, where the second value is only the range string.
                    # Resolve the keyed Table object explicitly; otherwise a
                    # supported table is reported as observed with an empty
                    # ref and default header/totals flags.
                    for name in ws.tables.keys():
                        table = ws.tables[name]
                        table_id = f"{ws.title}!table:{name}"
                        records.append(
                            _record(
                                "table",
                                table_id,
                                object_name=str(name),
                                object_sheet=ws.title,
                                 location=str(getattr(table, "ref", "")),
                                 ref=str(getattr(table, "ref", "")),
                                 display_name=str(getattr(table, "displayName", name) or name),
                                 header_row_count=int(getattr(table, "headerRowCount", 1) or 0),
                                 header_row=bool(getattr(table, "headerRowCount", 1)),
                                 totals_row_shown=bool(getattr(table, "totalsRowShown", 0)),
                                 totals_row=bool(getattr(table, "totalsRowShown", 0)),
                            )
                        )
                if request.kind in {"directory", "validation"}:
                    validations = getattr(getattr(ws, "data_validations", None), "dataValidation", []) or []
                    for index, validation in enumerate(validations, start=1):
                        validation_id = f"{ws.title}!validation_{index}"
                        records.append(
                            _record(
                                "validation",
                                validation_id,
                                object_name=f"validation_{index}",
                                object_sheet=ws.title,
                                location=str(getattr(validation, "sqref", "")),
                                validation_type=str(getattr(validation, "type", "")),
                                operator=str(getattr(validation, "operator", "")),
                                formula1=getattr(validation, "formula1", None),
                                formula2=getattr(validation, "formula2", None),
                                allow_blank=getattr(validation, "allowBlank", None),
                            )
                        )
            if request.kind in {"directory", "name"}:
                for name, defined in workbook.defined_names.items():
                    records.append(
                        _record(
                            "name",
                            f"name:{name}",
                            object_name=str(name),
                            attr_text=str(getattr(defined, "attr_text", "") or ""),
                            local_sheet_id=getattr(defined, "localSheetId", None),
                            hidden=getattr(defined, "hidden", None),
                        )
                    )
        finally:
            workbook.close()

        # ``directory`` is a deliberately shallow index.  A requested object
        # id is exact/case-insensitive only; never fuzzy-match two same-named
        # objects across sheets or candidates.
        if request.kind == "directory" and not include_state:
            records = [
                {
                    key: value
                    for key, value in item.items()
                    if key in {"kind", "id", "name", "sheet", "location"}
                }
                for item in records
            ]
        if request.object_id:
            exact = [item for item in records if str(item.get("id") or "") == request.object_id]
            if not exact:
                folded = [
                    item
                    for item in records
                    if str(item.get("id") or "").casefold() == request.object_id.casefold()
                ]
                exact = folded if len(folded) == 1 else []
            records = exact
        if request.object_name:
            exact = [
                item for item in records
                if str(item.get("name") or "") == request.object_name
            ]
            if len(exact) > 1:
                result = WorkbookState(
                    status="unavailable",
                    source=source,
                    version_bound_to=str(version_bound_to or "input"),
                    kind=request.kind,
                    supported_kinds=SUPPORTED_OBJECT_KINDS,
                    message="object name is ambiguous; use object_id",
                    candidate_identities=_candidate_identity_projection(exact),
                ).to_dict()
                self._object_states[cache_key] = copy.deepcopy(result)
                return result
            if not exact:
                folded = [
                    item for item in records
                    if str(item.get("name") or "").casefold() == request.object_name.casefold()
                ]
                if len(folded) == 1:
                    exact = folded
                elif len(folded) > 1:
                    result = WorkbookState(
                        status="unavailable",
                        source=source,
                        version_bound_to=str(version_bound_to or "input"),
                        kind=request.kind,
                        supported_kinds=SUPPORTED_OBJECT_KINDS,
                        message="object name is ambiguous; use object_id",
                        candidate_identities=_candidate_identity_projection(folded),
                    ).to_dict()
                    self._object_states[cache_key] = copy.deepcopy(result)
                    return result
            if len(exact) > 1:
                result = WorkbookState(
                    status="unavailable",
                    source=source,
                    version_bound_to=str(version_bound_to or "input"),
                    kind=request.kind,
                    supported_kinds=SUPPORTED_OBJECT_KINDS,
                    message="object name is ambiguous; use object_id",
                    candidate_identities=_candidate_identity_projection(exact),
                ).to_dict()
                self._object_states[cache_key] = copy.deepcopy(result)
                return result
            records = exact
        if request.object_id and request.object_name:
            # Both selectors are assertions about the same identity.  Never
            # silently prefer one when they disagree.
            if len(records) != 1 or str(records[0].get("id") or "").casefold() != request.object_id.casefold():
                result = WorkbookState(
                    status="unavailable",
                    source=source,
                    version_bound_to=str(version_bound_to or "input"),
                    kind=request.kind,
                    supported_kinds=SUPPORTED_OBJECT_KINDS,
                    message="object_id and object_name identify different objects",
                ).to_dict()
                self._object_states[cache_key] = copy.deepcopy(result)
                return result

        # Object-level pagination is not enough for charts, conditional
        # formatting and large sheet layouts: a caller that asks for the same
        # object again must be able to continue reading its bounded list
        # properties.  Keep the full factual list internally, then expose a
        # deterministic window with an explicit continuation offset.
        if request.kind != "directory" or include_state:
            property_offset = request.property_offset
            property_limit = request.property_limit
            for record in records:
                if not isinstance(record, dict):
                    continue
                for field_name in _PAGED_OBJECT_FIELDS:
                    value = record.get(field_name)
                    if not isinstance(value, list):
                        continue
                    total = len(value)
                    page = value[property_offset : property_offset + property_limit]
                    record[field_name] = page
                    record[f"{field_name}_offset"] = property_offset
                    record[f"{field_name}_total"] = total
                    next_offset = property_offset + len(page)
                    record[f"{field_name}_next_offset"] = (
                        next_offset if next_offset < total else None
                    )
                    record[f"{field_name}_truncated"] = next_offset < total or property_offset > 0

        all_fields = sorted(
            {
                key
                for item in records
                for key in item
                if key not in {"kind", "id", "name", "sheet", "location"}
            },
            key=str.casefold,
        )
        unknown_fields = [field for field in request.fields if field not in all_fields]
        if request.fields:
            keep = {"kind", "id", "name", "sheet", "location", *request.fields}
            for field_name in request.fields:
                if field_name in _PAGED_OBJECT_FIELDS:
                    keep.update(
                        {
                            f"{field_name}_offset",
                            f"{field_name}_total",
                            f"{field_name}_next_offset",
                            f"{field_name}_truncated",
                        }
                    )
            records = [
                {key: value for key, value in item.items() if key in keep}
                for item in records
            ]
            if unknown_fields:
                for item in records:
                    item["field_status"] = {
                        field: "unsupported" if field in unknown_fields else "observed"
                        for field in request.fields
                    }

        total = len(records)
        page = records[request.offset : request.offset + request.limit]
        status: str = "observed" if total else "absent"
        next_offset = request.offset + len(page) if request.offset + len(page) < total else None
        if next_offset is not None:
            status = "truncated"
        if unknown_fields and status == "observed":
            status = "partial"
        result = WorkbookState(
            status=status,  # type: ignore[arg-type]
            source=source,
            version_bound_to=str(version_bound_to or "input"),
            kind=request.kind,
            objects=tuple(page),
            total_count=total,
            next_offset=next_offset,
            supported_kinds=SUPPORTED_OBJECT_KINDS,
            supported_fields=tuple(all_fields),
            message=(
                "one or more requested fields are unsupported"
                if unknown_fields
                else ""
            ),
            fields_unavailable=tuple(unknown_fields),
        ).to_dict()
        result = _fit_object_response(result)
        self._object_states[cache_key] = copy.deepcopy(result)
        return result

    def _inspect_reference_facts(
        self,
        path: Path,
        index: _FormulaIndex,
        roots: list[tuple[str, str]],
        *,
        roots_by_reference: dict[tuple[str, str], list[str]],
        formula_cache: _FormulaCacheIndex | None = None,
    ) -> list[dict[str, Any]]:
        """Read deduplicated direct-reference facts with bounded nearby text.

        The formula index supplies the roots; this method only observes the
        current workbook version.  It never infers labels or expands a range
        beyond the already bounded direct-reference set.
        """

        if not roots:
            return []

        large_workbook = is_large_workbook_package(path)
        if large_workbook:
            return self._inspect_reference_facts_streaming(path, index, roots, roots_by_reference)

        results: list[dict[str, Any]] = []
        workbook = load_workbook(
            path,
            data_only=False,
            keep_links=False,
            keep_vba=path.suffix.casefold() in {".xlsm", ".xltm"},
        )
        try:
            for sheet_key, coordinate in roots:
                sheet_name, resolution = _resolve_sheet_name(workbook.sheetnames, sheet_key)
                if sheet_name is None:
                    results.append(
                        {
                            "sheet": sheet_key,
                            "cell": coordinate,
                            "status": "unresolved",
                            "reason": f"sheet_{resolution}",
                            "referenced_by": roots_by_reference.get((sheet_key, coordinate), []),
                            "nearby_text": [],
                            "nearby_text_truncated": False,
                        }
                    )
                    continue
                worksheet = workbook[sheet_name]
                cell = worksheet[coordinate]
                cached = (
                    formula_cache.cells.get(_cell_key(sheet_name, coordinate))
                    if formula_cache is not None
                    else None
                )
                fact = _basic_openpyxl_fact(
                    cell,
                    date_system=date_system_from_openpyxl(workbook),
                    cached_value=(cached.value if cached is not None else _NO_CACHED_VALUE),
                    cache_present=(cached.present if cached is not None else False),
                    cache_value_present=(cached.value_present if cached is not None else False),
                    cache_data_type=(cached.data_type if cached is not None else None),
                )
                nearby, nearby_truncated = _nearby_text_openpyxl(
                    worksheet,
                    cell.row,
                    cell.column,
                    include_truncation=True,
                )
                source_fact: dict[str, Any] = {
                    "sheet": sheet_name,
                    "cell": coordinate,
                    "status": "observed",
                    "value": fact.get("value"),
                    "formula": fact.get("formula"),
                    "calculation_status": fact.get("calculation_status"),
                    # Keep the direct-reference record self-contained.  The
                    # nested storage/display copies remain for compatibility,
                    # while these exact scalar fields let a model compare a
                    # source cell without reopening the workbook.
                    "style_id": fact.get("style_id"),
                    "number_format": fact.get("number_format"),
                    "referenced_by": roots_by_reference.get(
                        (_cell_key(sheet_name, coordinate)[0], coordinate),
                        [],
                    ),
                    "nearby_text": nearby,
                    "nearby_text_truncated": nearby_truncated,
                }
                if "calculated_value" in fact:
                    source_fact["calculated_value"] = fact["calculated_value"]
                source_fact["storage"] = fact.get("storage")
                source_fact["display"] = fact.get("display")
                results.append(source_fact)
        finally:
            workbook.close()
        return results

    def _inspect_reference_facts_streaming(
        self,
        path: Path,
        index: _FormulaIndex | None,
        roots: list[tuple[str, str]],
        roots_by_reference: dict[tuple[str, str], list[str]],
        *, left_limit: int = _NEARBY_TEXT_LEFT, include_formula_labels: bool = False,
    ) -> list[dict[str, Any]]:
        requested_order = list(dict.fromkeys(roots))
        requested = set(requested_order)
        by_sheet: dict[str, list[tuple[str, str]]] = defaultdict(list)
        for sheet_key, coordinate in requested:
            by_sheet[sheet_key].append((sheet_key, coordinate))
        records: dict[tuple[str, str], dict[str, Any]] = {}
        nearby: dict[tuple[str, str], list[tuple[int, int, dict[str, Any]]]] = defaultdict(list)
        with StreamingWorkbook(path) as workbook:
            sheet_names=tuple(workbook.sheet_names)
            canonical = {name.casefold(): name for name in workbook.sheet_names}
            for sheet_key, target_coordinates in by_sheet.items():
                sheet_name = canonical.get(sheet_key.casefold())
                if sheet_name is None:
                    for _sheet_key, coordinate in target_coordinates:
                        missing_key = _cell_key(sheet_key, coordinate)
                        records[missing_key] = {
                            "sheet": sheet_key,
                            "cell": coordinate,
                            "status": "unresolved",
                            "reason": "sheet_missing",
                            "referenced_by": roots_by_reference.get(missing_key, []),
                            "nearby_text": [],
                            "nearby_text_truncated": False,
                        }
                    continue
                target_positions = [
                    (coordinate, range_boundaries(coordinate)[1], range_boundaries(coordinate)[0])
                    for _sheet, coordinate in target_coordinates
                ]
                for cell in workbook.iter_cells(sheet_name):
                    key = _cell_key(sheet_name, cell.coordinate)
                    if key in requested:
                        fact = _basic_stream_fact(
                            cell,
                            workbook.number_format(cell.style_id),
                            date_system=workbook.date_system,
                        )
                        records[key] = {
                            "sheet": sheet_name,
                            "cell": cell.coordinate,
                            "status": "observed",
                            "value": fact.get("value"),
                            "formula": fact.get("formula"),
                            "calculation_status": fact.get("calculation_status"),
                            "style_id": fact.get("style_id"),
                            "number_format": fact.get("number_format"),
                            "storage": fact.get("storage"),
                            "display": fact.get("display"),
                            "referenced_by": roots_by_reference.get(key, []),
                            "nearby_text": [],
                            "nearby_text_truncated": False,
                        }
                        if "calculated_value" in fact:
                            records[key]["calculated_value"] = fact["calculated_value"]
                    formula_label=False
                    if cell.formula is not None:
                        if not include_formula_labels:continue
                        # Only formulas inside an existing label window can
                        # contribute a label. Keep requested facts above intact,
                        # but avoid tokenizing unrelated worksheet formulas.
                        if not any(
                            (cell.row == target_row and 0 < target_column - cell.column <= left_limit)
                            or (cell.column == target_column and 0 < target_row - cell.row <= _NEARBY_TEXT_ABOVE)
                            for _coordinate, target_row, target_column in target_positions
                        ):
                            continue
                        # A cached textual formula or a pure cell link may be
                        # a label; retain uncertainty and never evaluate it.
                        from openpyxl.formula.tokenizer import Tokenizer
                        try:tokens=Tokenizer(cell.formula).items
                        except Exception:tokens=[]  # Unsupported formula is not an evaluated label.
                        operand=[t for t in tokens if t.type!='WHITE-SPACE']
                        pure_link=(len(operand)==1 and operand[0].subtype=='RANGE') or (
                            len(operand)==2 and operand[0].value=='+' and operand[1].subtype=='RANGE')
                        if not (isinstance(cell.value,str) and cell.value.strip() or pure_link):continue
                        formula_label=True
                    elif not isinstance(cell.value,str) or not cell.value.strip():continue
                    for _coordinate, target_row, target_column in target_positions:
                        distance = None
                        relation_rank = 0
                        if cell.row == target_row and 0 < target_column - cell.column <= left_limit:
                            distance = target_column - cell.column
                            relation_rank = 1
                        elif cell.column == target_column and 0 < target_row - cell.row <= _NEARBY_TEXT_ABOVE:
                            distance = target_row - cell.row
                            relation_rank = 0
                        if distance is None:
                            continue
                        target_key = _cell_key(sheet_name, _coordinate)
                        nearby[target_key].append(
                            (
                                int(distance),
                                relation_rank,
                                {
                                    "cell": cell.coordinate,
                                    "text": str(cell.value) if cell.value is not None else '',
                                    "relation": "same_column_above" if relation_rank == 0 else "same_row_left",
                                    **({'formula':cell.formula,'cache_status':_basic_stream_fact(
                                        cell,workbook.number_format(cell.style_id),date_system=workbook.date_system).get('calculation_status'),
                                        'observed_value':cell.value}
                                        if formula_label else {}),
                                },
                            )
                        )
            merged_ranges_by_sheet = {
                name.casefold(): workbook.sheet_structure_signature(name).get("merged_ranges") or []
                for name in workbook.sheet_names
                if name.casefold() in by_sheet
            }
        for key, items in nearby.items():
            records.setdefault(
                key,
                {
                    "sheet": key[0],
                    "cell": key[1],
                    "status": "unresolved",
                    "reason": "cell_not_instantiated",
                    "referenced_by": roots_by_reference.get(key, []),
                    "nearby_text": [],
                    "nearby_text_truncated": False,
                },
            )
            records[key]["nearby_text"] = _bounded_nearby_text(
                items,
                merged_ranges=merged_ranges_by_sheet.get(key[0], []),
                balanced_relations=include_formula_labels,
            )
            records[key]["nearby_text_truncated"] = len(items) > _MAX_NEARBY_TEXT
        for key in requested_order:
            if key not in records:
                records[key] = {
                    "sheet": _sheet_case(index.sheet_names if index is not None else sheet_names, key[0]),
                    "cell": key[1],
                    "status": "unresolved",
                    "reason": "cell_not_instantiated",
                    "referenced_by": roots_by_reference.get(key, []),
                    "nearby_text": [],
                    "nearby_text_truncated": False,
                }
        return [records[key] for key in requested_order]

    def _inspect_openpyxl(
        self,
        path: Path,
        requests: list[tuple[str, str]],
        *,
        radius: int,
        formula_cache: _FormulaCacheIndex | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        workbook = load_workbook(
            path,
            data_only=False,
            keep_links=False,
            keep_vba=path.suffix.casefold() in {".xlsm", ".xltm"},
        )
        facts: list[dict[str, Any]] = []
        missing: list[dict[str, Any]] = []
        try:
            for requested_sheet, coordinate in requests:
                sheet_name, resolution = _resolve_sheet_name(workbook.sheetnames, requested_sheet)
                if sheet_name is None:
                    missing.append({"sheet": requested_sheet, "cell": coordinate, "reason": f"sheet_{resolution}"})
                    continue
                worksheet = workbook[sheet_name]
                min_col, min_row, _max_col, _max_row = range_boundaries(coordinate)
                cell = worksheet.cell(row=min_row, column=min_col)
                date_system = date_system_from_openpyxl(workbook)
                cached = (
                    formula_cache.cells.get(_cell_key(sheet_name, coordinate))
                    if formula_cache is not None
                    else None
                )
                fact = _basic_openpyxl_fact(
                    cell,
                    include_style_detail=True,
                    date_system=date_system,
                    cached_value=(cached.value if cached is not None else _NO_CACHED_VALUE),
                    cache_present=(cached.present if cached is not None else False),
                    cache_value_present=(cached.value_present if cached is not None else False),
                    cache_data_type=(cached.data_type if cached is not None else None),
                )
                fact.update(
                    {
                        "sheet": sheet_name,
                        "sheet_resolution": resolution,
                        "merged_range": _merged_range_for_coordinate(worksheet.merged_cells.ranges, coordinate),
                        "nearest_nonempty_left": _nearest_openpyxl(
                            worksheet,
                            min_row,
                            min_col,
                            axis="left",
                            date_system=date_system,
                            formula_cache=formula_cache,
                        ),
                        "nearest_nonempty_above": _nearest_openpyxl(
                            worksheet,
                            min_row,
                            min_col,
                            axis="above",
                            date_system=date_system,
                            formula_cache=formula_cache,
                        ),
                        "local_context": _openpyxl_context(
                            worksheet,
                            min_row,
                            min_col,
                            radius,
                            date_system=date_system,
                            formula_cache=formula_cache,
                        ),
                    }
                )
                facts.append(fact)
        finally:
            workbook.close()
        return facts, missing

    def _inspect_streaming(
        self,
        path: Path,
        requests: list[tuple[str, str]],
        *,
        radius: int,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        facts: list[dict[str, Any]] = []
        missing: list[dict[str, Any]] = []
        with StreamingWorkbook(path) as workbook:
            grouped: dict[str, list[tuple[str, int, int, str]]] = defaultdict(list)
            for requested_sheet, coordinate in requests:
                sheet_name, resolution = _resolve_sheet_name(workbook.sheet_names, requested_sheet)
                if sheet_name is None:
                    missing.append({"sheet": requested_sheet, "cell": coordinate, "reason": f"sheet_{resolution}"})
                    continue
                column, row, _max_col, _max_row = range_boundaries(coordinate)
                grouped[sheet_name].append((coordinate, row, column, resolution))
            for sheet_name, targets in grouped.items():
                context_coordinates: set[str] = set()
                for _coordinate, row, column, _resolution in targets:
                    for current_row in range(max(1, row - radius), row + radius + 1):
                        for current_column in range(max(1, column - radius), column + radius + 1):
                            context_coordinates.add(f"{get_column_letter(current_column)}{current_row}")
                records: dict[str, dict[str, Any]] = {}
                nearest_left: dict[str, dict[str, Any]] = {}
                nearest_above: dict[str, dict[str, Any]] = {}
                for cell in workbook.iter_cells(sheet_name):
                    basic = None
                    if cell.coordinate in context_coordinates:
                        basic = _basic_stream_fact(
                            cell,
                            workbook.number_format(cell.style_id),
                            date_system=workbook.date_system,
                        )
                        records[cell.coordinate] = basic
                    if cell.semantic_value is None:
                        continue
                    for coordinate, row, column, _resolution in targets:
                        if cell.row == row and max(1, column - _MAX_NEAREST_SCAN) <= cell.column < column:
                            nearest_left[coordinate] = _basic_stream_fact(
                                cell,
                                workbook.number_format(cell.style_id),
                                date_system=workbook.date_system,
                            )
                        if cell.column == column and max(1, row - _MAX_NEAREST_SCAN) <= cell.row < row:
                            nearest_above[coordinate] = _basic_stream_fact(
                                cell,
                                workbook.number_format(cell.style_id),
                                date_system=workbook.date_system,
                            )
                merged_ranges = workbook.sheet_structure_signature(sheet_name).get("merged_ranges") or []
                for coordinate, row, column, resolution in targets:
                    target = dict(records.get(coordinate) or build_cell_fact(
                        coordinate=coordinate,
                        value=None,
                        data_type="n",
                        number_format="General",
                        date_system=workbook.date_system,
                        source="streaming_ooxml_missing_cell",
                    ))
                    target.update(
                        {
                            "sheet": sheet_name,
                            "sheet_resolution": resolution,
                            "merged_range": _merged_range_for_coordinate(merged_ranges, coordinate),
                            "nearest_nonempty_left": nearest_left.get(coordinate),
                            "nearest_nonempty_above": nearest_above.get(coordinate),
                             "local_context": _stream_context(
                                 records, row, column, radius, date_system=workbook.date_system,
                             ),
                            "style_detail_status": "style_id_and_number_format_only_in_streaming_mode",
                        }
                    )
                    facts.append(target)
        return facts, missing


def _nearest_openpyxl(
    worksheet: Any,
    row: int,
    column: int,
    *,
    axis: str,
    date_system: int | None = None,
    formula_cache: _FormulaCacheIndex | None = None,
) -> dict[str, Any] | None:
    if axis == "left":
        coordinates = ((row, current) for current in range(column - 1, max(0, column - _MAX_NEAREST_SCAN - 1), -1))
    else:
        coordinates = ((current, column) for current in range(row - 1, max(0, row - _MAX_NEAREST_SCAN - 1), -1))
    for current_row, current_column in coordinates:
        if current_row < 1 or current_column < 1:
            continue
        cell = worksheet.cell(row=current_row, column=current_column)
        if cell.value is not None:
            cached = (
                formula_cache.cells.get(_cell_key(worksheet.title, str(cell.coordinate)))
                if formula_cache is not None
                else None
            )
            return _basic_openpyxl_fact(
                cell,
                date_system=date_system,
                cached_value=(cached.value if cached is not None else _NO_CACHED_VALUE),
                cache_present=(cached.present if cached is not None else False),
                cache_value_present=(cached.value_present if cached is not None else False),
                cache_data_type=(cached.data_type if cached is not None else None),
            )
    return None


def _bounded_nearby_text(
    items: Iterable[tuple[int, int, dict[str, Any]]],
    *,
    merged_ranges: Iterable[Any] = (),
    balanced_relations: bool = False,
) -> list[dict[str, Any]]:
    """Return deterministic, bounded text candidates with merge anchors."""

    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    ordered = sorted(
        items,
        key=lambda value: (
            int(value[0]),
            int(value[1]),
            str(value[2].get("cell") or ""),
        ),
    )
    if balanced_relations:
        # A column's nearby headers must not consume all four positions and
        # hide a farther row label. Prefer observed text within each relation;
        # unknown cell-linked captions remain candidates, not invented text.
        def rank(value):
            item=value[2]
            unknown=('formula' in item and not isinstance(item.get('observed_value'),str))
            return (unknown,int(value[0]),str(item.get('cell') or ''))
        groups=[sorted([x for x in ordered if x[1]==kind],key=rank) for kind in (0,1)]
        heads=[g[0] for g in groups if g]
        ordered=heads+sorted([x for g in groups for x in g[1:]],key=rank)
    for _distance, _relation_rank, item in ordered:
        coordinate = str(item.get("cell") or "").replace("$", "").upper()
        if not coordinate or coordinate in seen:
            continue
        seen.add(coordinate)
        raw_text = str(item.get("text") or "")
        record = {
            "cell": coordinate,
            "text": raw_text[:240],
            "relation": str(item.get("relation") or ""),
            **{k:item[k] for k in ('formula','cache_status','observed_value') if k in item},
        }
        if len(raw_text) > 240:
            record["text_truncated"] = True
        merged = _merged_range_for_coordinate(merged_ranges, coordinate)
        if merged:
            record["merged_range"] = merged
            try:
                left, top, _right, _bottom = range_boundaries(merged)
                record["anchor_cell"] = f"{get_column_letter(left)}{top}"
            except (TypeError, ValueError):
                pass
        result.append(record)
        if len(result) >= _MAX_NEARBY_TEXT:
            break
    return result


def _nearby_text_openpyxl(
    worksheet: Any,
    row: int,
    column: int,
    *,
    include_truncation: bool = False,
) -> list[dict[str, Any]] | tuple[list[dict[str, Any]], bool]:
    items: list[tuple[int, int, dict[str, Any]]] = []
    for distance in range(1, _NEARBY_TEXT_LEFT + 1):
        current_column = column - distance
        if current_column < 1:
            break
        cell = worksheet.cell(row=row, column=current_column)
        if (
            isinstance(cell.value, str)
            and cell.value.strip()
            and _openpyxl_formula_text(cell) is None
        ):
            items.append(
                (
                    distance,
                    1,
                    {
                        "cell": cell.coordinate,
                        "text": cell.value,
                        "relation": "same_row_left",
                    },
                )
            )
    for distance in range(1, _NEARBY_TEXT_ABOVE + 1):
        current_row = row - distance
        if current_row < 1:
            break
        cell = worksheet.cell(row=current_row, column=column)
        if (
            isinstance(cell.value, str)
            and cell.value.strip()
            and _openpyxl_formula_text(cell) is None
        ):
            items.append(
                (
                    distance,
                    0,
                    {
                        "cell": cell.coordinate,
                        "text": cell.value,
                        "relation": "same_column_above",
                    },
                )
            )
    bounded = _bounded_nearby_text(items, merged_ranges=worksheet.merged_cells.ranges)
    if include_truncation:
        return bounded, len(items) > _MAX_NEARBY_TEXT
    return bounded


def _openpyxl_context(
    worksheet: Any,
    row: int,
    column: int,
    radius: int,
    *,
    date_system: int | None = None,
    formula_cache: _FormulaCacheIndex | None = None,
) -> list[dict[str, Any]]:
    context = []
    for current_row in range(max(1, row - radius), min(int(worksheet.max_row or row), row + radius) + 1):
        for current_column in range(max(1, column - radius), min(int(worksheet.max_column or column), column + radius) + 1):
            cell = worksheet.cell(row=current_row, column=current_column)
            cached = (
                formula_cache.cells.get(_cell_key(worksheet.title, str(cell.coordinate)))
                if formula_cache is not None
                else None
            )
            fact = _basic_openpyxl_fact(
                cell,
                date_system=date_system,
                cached_value=(cached.value if cached is not None else _NO_CACHED_VALUE),
                cache_present=(cached.present if cached is not None else False),
                cache_value_present=(cached.value_present if cached is not None else False),
                cache_data_type=(cached.data_type if cached is not None else None),
            )
            fact["formula_shape"] = formula_shape(fact["formula"]) if fact.get("formula") else None
            context.append(fact)
    return context


def _stream_context(
    records: dict[str, dict[str, Any]],
    row: int,
    column: int,
    radius: int,
    *,
    date_system: int | None = None,
) -> list[dict[str, Any]]:
    context = []
    for current_row in range(max(1, row - radius), row + radius + 1):
        for current_column in range(max(1, column - radius), column + radius + 1):
            coordinate = f"{get_column_letter(current_column)}{current_row}"
            fact = dict(records.get(coordinate) or build_cell_fact(
                coordinate=coordinate,
                value=None,
                data_type="n",
                number_format="General",
                date_system=date_system,
                source="streaming_ooxml_missing_cell",
            ))
            fact["formula_shape"] = formula_shape(fact["formula"]) if fact.get("formula") else None
            context.append(fact)
    return context


def _sheet_case(sheet_names: Iterable[str], folded: str) -> str:
    return next((name for name in sheet_names if name.casefold() == folded.casefold()), folded)


def _display_key(sheet_names: Iterable[str], key: tuple[str, str]) -> str:
    return _public_cell_id(_sheet_case(sheet_names, key[0]), key[1])


def _cyclic_components(
    adjacency: dict[tuple[str, str], tuple[tuple[str, str], ...]],
) -> tuple[tuple[tuple[str, str], ...], ...]:
    index = 0
    stack: list[tuple[str, str]] = []
    on_stack: set[tuple[str, str]] = set()
    indices: dict[tuple[str, str], int] = {}
    lowlink: dict[tuple[str, str], int] = {}
    components: list[tuple[tuple[str, str], ...]] = []

    def connect(node: tuple[str, str]) -> None:
        nonlocal index
        indices[node] = index
        lowlink[node] = index
        index += 1
        stack.append(node)
        on_stack.add(node)
        for target in adjacency.get(node, ()):
            if target not in indices:
                connect(target)
                lowlink[node] = min(lowlink[node], lowlink[target])
            elif target in on_stack:
                lowlink[node] = min(lowlink[node], indices[target])
        if lowlink[node] != indices[node]:
            return
        component: list[tuple[str, str]] = []
        while stack:
            member = stack.pop()
            on_stack.remove(member)
            component.append(member)
            if member == node:
                break
        if len(component) > 1 or node in adjacency.get(node, ()):
            components.append(tuple(sorted(component)))

    for node in adjacency:
        if node not in indices:
            connect(node)
    return tuple(sorted(components))
