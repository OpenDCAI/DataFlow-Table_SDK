from __future__ import annotations

import json
import asyncio
import logging
import re
from contextvars import ContextVar
from copy import deepcopy, copy
from datetime import date, datetime
from functools import wraps
from pathlib import Path
from typing import Any, Callable

import pandas as pd
from openpyxl import load_workbook
from openpyxl.cell.cell import MergedCell
from openpyxl.utils import get_column_letter
from openpyxl.utils.cell import range_boundaries

from claude_agent_sdk import create_sdk_mcp_server, tool
from .observation_transport import ObservationTransport, root_continuation_arguments
from .tool_surface import (
    QUERY_REGISTRY,
    TARGET_KEYS,
    INSPECTION_SCHEMA,
    CORE_INSPECTION_SCHEMA,
    query_arguments,
    query_contract,
    unify_continuations,
)

from ..runtime.candidate_probe import (
    CandidateProbeSession,
    _formula_anomaly_advisories,
)
from ..runtime.workbook_evidence_store import (
    WORKBOOK_EVIDENCE_SUFFIXES,
    WorkbookEvidenceStore,
    _basic_openpyxl_fact,
    _openpyxl_formula_text,
    _basic_stream_fact,
    _read_workbook_identity,
)
from ..runtime.workbook_public_profile import compact_sheet_structure
from ..runtime.workbook_streaming import StreamingWorkbook, is_large_workbook_package
from ..runtime.workbook_sheet_roles import SheetRole, formula_shape, normalize_sheet_role_name
from ..runtime.workbook_contract import (
    WORKBOOK_PARAMETER_CONTRACTS,
    COLOR_INPUT_DESCRIPTION,
    PIVOT_AGGREGATES, PIVOT_DISPLAY_MODES,
    CHART_TYPES, CHART_SUBTYPES, MARKER_STYLES, LEGEND_POSITIONS,
    DATA_LABEL_PROPERTIES, DATA_LABEL_POSITIONS, TRENDLINE_TYPES, TRENDLINE_PROPERTIES,
    WorkbookProtocolError,
    json_safe,
    normalize_enum,
    require_integer,
    require_strict_bool,
    structured_formula,
)
from ..runtime.observation_contract import (
    OBSERVATION_FIELDS as _CELL_OBSERVATION_FIELDS,
    normalize_observation_fields as _normalize_observation_fields_shared,
    normalize_observe_requests as _normalize_observe_requests_shared,
)
from ..runtime.fair_pagination import (
    FairPageBudgetError,
    plan_fair_first_page,
)
from ..runtime.cell_fact_contract import (
    normalize_cell_fact as _normalize_cell_fact_shared,
    project_cell_fact_access as _project_cell_fact_access_shared,
    project_cell_fact as _project_cell_fact_shared,
    read_cell_facts as _read_cell_facts_shared,
)
from ..runtime.investigation import _read_capture, _MAX_PERSIST_OUTPUT_BYTES


def _track_tool_activity(tools, session):
    """Track actual local handlers without changing schemas or return values."""
    if session is None:
        return tools
    wrapped = []
    for item in tools:
        cloned = copy(item)
        handler = item.handler
        async def tracked(args, _handler=handler):
            session.active_tool_calls = int(getattr(session, "active_tool_calls", 0)) + 1
            try:
                return await _handler(args)
            finally:
                session.active_tool_calls -= 1
        cloned.handler = tracked
        wrapped.append(cloned)
    return wrapped


_MAX_PREVIEW_ROWS = 80
_MAX_PREVIEW_COLUMNS = 40
_MAX_PREVIEW_CELLS = 1_200
_MAX_CELL_FACTS = 320
_MAX_RANGE_BATCH_ITEMS = 8
_MAX_RANGE_BATCH_CELLS = 4_096
_MAX_EXECUTE_OBSERVE_CELLS = 20
_MAX_EXECUTE_OBSERVE_REQUESTS = 8
_DEFAULT_WHOLE_SHEET_BYTES = 36_000
_TABULAR_SUFFIXES = frozenset(
    {
        ".csv",
        ".tsv",
        ".json",
        ".jsonl",
        ".ndjson",
        ".parquet",
        ".xls",
        *WORKBOOK_EVIDENCE_SUFFIXES,
    }
)


class _WorkbookReadVersionScope:
    """Pin one external observation to immutable workbook identities."""

    def __init__(self) -> None:
        self._identities: dict[str, tuple[int, int, int, int, str]] = {}

    @staticmethod
    def _key(path: str | Path) -> str:
        return str(Path(path).resolve()).casefold()

    def capture(self, path: str | Path) -> tuple[int, int, int, int, str]:
        key = self._key(path)
        identity = self._identities.get(key)
        if identity is None:
            identity = _read_workbook_identity(Path(path).resolve()).signature
            self._identities[key] = identity
        return identity

    def verify(self) -> None:
        for raw_path, expected in self._identities.items():
            current = _read_workbook_identity(Path(raw_path)).signature
            if current != expected:
                raise RuntimeError("workbook_changed_during_observation")


_ACTIVE_WORKBOOK_READ_SCOPE: ContextVar[_WorkbookReadVersionScope | None] = ContextVar(
    "tableflow_active_workbook_read_scope", default=None
)


def _versioned_workbook_reader(function):
    """Share a content identity across nested readers, verify at outer exit."""

    @wraps(function)
    def wrapped(file_path, *args, **kwargs):
        scope = _ACTIVE_WORKBOOK_READ_SCOPE.get()
        owns_scope = scope is None
        token = None
        if owns_scope:
            scope = _WorkbookReadVersionScope()
            token = _ACTIVE_WORKBOOK_READ_SCOPE.set(scope)
        signature = scope.capture(file_path)
        kwargs.setdefault("_identity_signature", signature)
        try:
            result = function(file_path, *args, **kwargs)
            if owns_scope:
                scope.verify()
            return result
        finally:
            if owns_scope and token is not None:
                _ACTIVE_WORKBOOK_READ_SCOPE.reset(token)

    return wrapped


# ``fields`` is a model-facing projection only.  The evidence store and the
# Python ``read_facts`` ABI remain the source of truth and keep returning their
# historical shape.  Keeping the names here in one place prevents the MCP
# tools from growing subtly different field vocabularies.
_OBSERVATION_SCHEMA_VERSION = "tableflow.processing.observation.v1"


# The contract is model-owned advisory metadata.  The schema describes the
# useful typed shape but deliberately leaves nested records extensible: an
# unfamiliar optional field must be reported in the receipt, not cause a
# valid executable script to be rejected before it runs.
_TASK_CONTRACT_TARGET_SCHEMA = {
    "type": "object",
    "properties": {
        "workbook": {"type": "string"},
        "sheet": {"type": "string"},
        "range": {"type": "string"},
        "facets": {
            "type": "array", "items": {"type": "string", "enum": ["value", "formula", "style"]},
        },
        "source_quote": {"type": "string"},
        "reason": {"type": "string"},
        "status": {"type": "string", "enum": ["explicit", "candidate"]},
        "change_mode": {
            "type": "string",
            "enum": ["fill_blank", "replace", "format", "structure", "create"],
        },
        "decision": {"type": "string", "enum": ["write", "no_change", "unresolved"]},
    },
    "additionalProperties": True,
}
_TASK_CONTRACT_SCHEMA = {
    "type": "object",
    "properties": {
        "explicit_constraints": {"type": "array", "items": {}},
        "write_targets": {
            "type": "array",
            "maxItems": 200,
            "items": _TASK_CONTRACT_TARGET_SCHEMA,
        },
        "formula_error_targets": {
            "type": "array",
            "maxItems": 80,
            "items": _TASK_CONTRACT_TARGET_SCHEMA,
        },
        "preserve_targets": {
            "type": "array",
            "maxItems": 200,
            "items": {
                "anyOf": [
                    {"type": "string"},
                    _TASK_CONTRACT_TARGET_SCHEMA,
                ]
            },
        },
        "search_hint_decisions": {
            "type": "array",
            "maxItems": 80,
            "items": _TASK_CONTRACT_TARGET_SCHEMA,
        },
        "unresolved": {"type": "array", "items": {}},
    },
    "additionalProperties": True,
}

# The detailed declaration is discoverable through processing_help(topic=
# 'planning'), but repeating it in every default tool schema consumes context
# and makes optional metadata look like an execution precondition.  Runtime
# validation still accepts the historical nested shape unchanged.
_TASK_CONTRACT_OPTIONAL_SCHEMA = {
    "type": "object",
    "description": (
        "Optional model-owned coverage metadata. Omit when it adds no value; "
        "call processing_help(topic='planning') for the full schema. "
        "Legacy fields remain accepted and conflicts are advisory."
    ),
    "additionalProperties": True,
}


# The native help examples are kept beside the public facade rather than
# extracted from a long prompt paragraph.  Each example is intentionally the
# smallest executable shape for that method; optional properties remain
# discoverable from the method signature/docstring.
_NATIVE_HELP_EXAMPLES = {
    "read": 'w.read("Sheet1", "A1:C8")',
    "read_facts": 'w.read_facts("Sheet1", "A1:C8", fields=["value", "formula"])',
    "write": (
        '# Synthetic example only; choose a task-authorized sheet/range in real work.\n'
        'name = w.add_sheet("WriteExample", 0)\n'
        'w.write(name, "A1:B2", [[1, 2], [3, 4]])\n'
        'w.write(name, "C1", [["=SUM(A1:B1)"]], formulas=True)'
    ),
    "edit_axis": 'w.edit_axis("Sheet1", "row", "insert", 3)',
    "sheets": 'w.sheets()',
    "add_sheet": 'name = w.add_sheet("Summary", 0); w.write(name, "A1", [["Total"]])',
    "copy_range": 'w.copy_range("Sheet1", "A1:B2", "Summary", "A1")',
    "pivot": (
        'w.pivot("Sheet1", "Pivot1", source_sheet="Sheet1", '
        'source_range="A1:D20", destination="A1", rows=["Category"], '
        'columns=[], filters=[], values=[{"field":"Amount", "aggregate":"sum"}])'
    ),
    "chart": (
        'w.chart("Sheet1", "Revenue", "line", '
        '[{"sheet":"Sheet1", "x":"A2:A10", "y":"B2:B10"}])'
    ),
    "update_chart": 'w.update_chart("Sheet1", "Revenue", title="Revenue")',
    "chart_info": 'w.chart_info("Sheet1", "Revenue")',
    "format_info": 'w.format_info("Sheet1", "A1:B2")',
    "format": 'w.format("Sheet1", "A1:B2", bold=True)',
    "objects": 'w.objects("Sheet1")',
    "filter": 'w.filter("Sheet1", "A1:D20", 1, "Open")',
    "observe": 'w.observe([{"kind":"cells", "sheet":"Sheet1", "cells":["A1"]}])',
}


def _positive_int(value: Any, default: int) -> int:
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return max(1, int(default))


def _request_int(
    args: dict[str, Any],
    name: str,
    *,
    default: int,
    minimum: int = 0,
    maximum: int | None = None,
) -> tuple[int | None, str | None]:
    """Parse a model-facing integer without bool/string coercion."""

    try:
        return require_integer(
            args.get(name),
            name,
            minimum=minimum,
            maximum=maximum,
            default=default,
        ), None
    except WorkbookProtocolError as exc:
        return None, str(exc)


def _request_bool(
    args: dict[str, Any],
    name: str,
    *,
    default: bool,
) -> tuple[bool | None, str | None]:
    try:
        return require_strict_bool(args.get(name), name, default=default), None
    except WorkbookProtocolError as exc:
        return None, str(exc)


def _bounded_preview_window(
    *,
    total_rows: int,
    total_columns: int,
    start_row: int = 1,
    start_column: int = 1,
    rows: int = 8,
    columns: int = 12,
    geometry_cell_budget: int | None = None,
    exact_requested_rectangle: bool = False,
) -> dict[str, Any]:
    """Resolve one explicit, cell-budgeted preview window.

    The caller can distinguish a complete small input from a bounded page. In
    particular, requested sizes are never silently clamped: the returned
    window and continuation offsets are part of the result.
    """

    row_start = _positive_int(start_row, 1)
    column_start = _positive_int(start_column, 1)
    requested_rows = _positive_int(rows, 8)
    requested_columns = _positive_int(columns, 12)
    available_rows = (
        requested_rows
        if exact_requested_rectangle
        else max(0, int(total_rows) - row_start + 1)
    )
    available_columns = (
        requested_columns
        if exact_requested_rectangle
        else max(0, int(total_columns) - column_start + 1)
    )
    if geometry_cell_budget is None:
        row_limit = _MAX_PREVIEW_ROWS
        column_limit = _MAX_PREVIEW_COLUMNS
        cell_limit = _MAX_PREVIEW_CELLS
    else:
        cell_limit = max(1, min(_MAX_RANGE_BATCH_CELLS, int(geometry_cell_budget)))
        row_limit = requested_rows
        column_limit = requested_columns
    returned_rows = min(requested_rows, row_limit, available_rows)
    returned_columns = min(requested_columns, column_limit, available_columns)
    if not returned_rows or not returned_columns:
        returned_rows = 0
        returned_columns = 0
    if returned_rows and returned_columns:
        if returned_columns > cell_limit:
            returned_columns = cell_limit
        if returned_rows * returned_columns > cell_limit:
            returned_rows = max(1, cell_limit // returned_columns)
    row_end = row_start + returned_rows - 1
    column_end = column_start + returned_columns - 1
    desired_rows = min(requested_rows, available_rows)
    desired_columns = min(requested_columns, available_columns)
    requested_end_row = row_start + desired_rows - 1 if desired_rows else row_start - 1
    requested_end_column = (
        column_start + desired_columns - 1 if desired_columns else column_start - 1
    )
    if exact_requested_rectangle:
        # A rectangle is complete relative to its request, not relative to
        # unrelated cells elsewhere on the worksheet.
        has_more_rows = bool(returned_rows and row_end < requested_end_row)
        has_more_columns = bool(
            returned_columns and column_end < requested_end_column
        )
        remaining_end_row = requested_end_row
        remaining_end_column = requested_end_column
        scope = "requested_range"
    else:
        # A sheet browse page describes where browsing may continue through
        # the stored sheet extent. It does not claim that the whole sheet was
        # read as one explicit rectangle.
        has_more_rows = bool(returned_rows and row_end < int(total_rows))
        has_more_columns = bool(
            returned_columns and column_end < int(total_columns)
        )
        remaining_end_row = int(total_rows)
        remaining_end_column = int(total_columns)
        scope = "sheet_browse"
    request_clamped = bool(
        returned_rows < desired_rows or returned_columns < desired_columns
    )
    remaining_rectangles: list[dict[str, int]] = []
    if not returned_rows or not returned_columns:
        if desired_rows and desired_columns:
            remaining_rectangles.append(
                {
                    "start_row": row_start,
                    "start_column": column_start,
                    "end_row": remaining_end_row,
                    "end_column": remaining_end_column,
                }
            )
    else:
        # The complement of the returned top-left rectangle is represented as
        # two disjoint rectangles: its right strip, then its lower strip.
        # This covers the full unread union when both dimensions were clipped.
        if column_end < remaining_end_column:
            remaining_rectangles.append(
                {
                    "start_row": row_start,
                    "start_column": column_end + 1,
                    "end_row": row_end,
                    "end_column": remaining_end_column,
                }
            )
        if row_end < remaining_end_row:
            remaining_rectangles.append(
                {
                    "start_row": row_end + 1,
                    "start_column": column_start,
                    "end_row": remaining_end_row,
                    "end_column": remaining_end_column,
                }
            )
    return {
        "requested_start_row": row_start,
        "requested_start_column": column_start,
        "requested_rows": requested_rows,
        "requested_columns": requested_columns,
        "requested_end_row": requested_end_row,
        "requested_end_column": requested_end_column,
        "returned_start_row": row_start,
        "returned_start_column": column_start,
        "returned_end_row": row_end if returned_rows else None,
        "returned_end_column": column_end if returned_columns else None,
        "returned_row_count": returned_rows,
        "returned_column_count": returned_columns,
        "returned_cell_count": returned_rows * returned_columns,
        "request_clamped_by_safety_budget": request_clamped or (
            geometry_cell_budget is not None
            and returned_rows * returned_columns < min(requested_rows, available_rows) * min(requested_columns, available_columns)
        ),
        "has_more_rows": has_more_rows,
        "has_more_columns": has_more_columns,
        "truncated": request_clamped or has_more_rows or has_more_columns,
        "scope": scope,
        "remaining_rectangles": remaining_rectangles,
        # Scalar offsets remain only where they identify a single continuation
        # direction unambiguously. Use remaining_rectangles for a two-axis
        # remainder instead of suggesting a diagonal skip.
        "next_start_row": (
            row_end + 1 if has_more_rows and not has_more_columns else None
        ),
        "next_start_column": (
            column_end + 1 if has_more_columns and not has_more_rows else None
        ),
        "safety_budget": (
            {
                "max_rows": _MAX_PREVIEW_ROWS,
                "max_columns": _MAX_PREVIEW_COLUMNS,
                "max_cells": _MAX_PREVIEW_CELLS,
            }
            if geometry_cell_budget is None
            else {
                "max_rows": None,
                "max_columns": None,
                "max_cells": cell_limit,
            }
        ),
    }


def _bounded_frame_preview(
    frame: pd.DataFrame,
    *,
    start_row: int = 1,
    start_column: int = 1,
    rows: int = 8,
    columns: int | None = None,
) -> dict[str, Any]:
    total_rows, total_columns = frame.shape
    requested_columns = total_columns if columns is None else columns
    window = _bounded_preview_window(
        total_rows=total_rows,
        total_columns=total_columns,
        start_row=start_row,
        start_column=start_column,
        rows=rows,
        columns=max(1, requested_columns),
    )
    row_start = int(window["returned_start_row"]) - 1
    column_start = int(window["returned_start_column"]) - 1
    row_count = int(window["returned_row_count"])
    column_count = int(window["returned_column_count"])
    selected = frame.iloc[
        row_start : row_start + row_count,
        column_start : column_start + column_count,
    ]
    return {
        "rows": int(total_rows),
        "columns": [str(column) for column in selected.columns],
        "total_rows": int(total_rows),
        "total_columns": int(total_columns),
        "preview": selected.astype(str).to_dict(orient="records"),
        "window": window,
    }


def _unrestricted_product_sheet_role(sheet_name: str) -> SheetRole:
    return SheetRole(
        "source",
        normalize_sheet_role_name(sheet_name),
        True,
        "no_explicit_input_transform_policy",
    )


def _formula_text(value: Any) -> str | None:
    """Return a stable formula string for scalar and array-formula cells."""

    if isinstance(value, str):
        return value if value.startswith("=") else None
    text = getattr(value, "text", None)
    return text if isinstance(text, str) and text.startswith("=") else None


def _style_color_signature(color: Any) -> str:
    if color is None:
        return "none"
    if color.type == "rgb" and color.rgb:
        return f"rgb:{str(color.rgb).upper()}"
    if color.type == "indexed" and color.indexed is not None:
        return f"indexed:{int(color.indexed)}"
    if color.type == "theme" and color.theme is not None:
        return f"theme:{int(color.theme)}:{float(color.tint or 0):g}"
    return str(color.type or "none")


def _cell_content_kind(value: Any, formula: str | None) -> str:
    if formula is not None:
        return "cross_sheet_formula" if "!" in formula else "same_sheet_formula"
    if structured_formula(value) is not None:
        return "data_table_formula"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if value is None:
        return "blank"
    return "text"


def _openpyxl_cell_fact(
    cell: Any,
    role: SheetRole,
    *,
    cached_value: Any = None,
    cache_present: bool = False,
    cache_value_present: bool | None = None,
    cache_data_type: str | None = None,
) -> dict[str, Any]:
    formula = _openpyxl_formula_text(cell)
    core = _basic_openpyxl_fact(
        cell,
        cached_value=cached_value,
        cache_present=cache_present,
        cache_value_present=cache_value_present,
        cache_data_type=cache_data_type,
    )
    fact: dict[str, Any] = {
        "cell": cell.coordinate,
        "content_kind": _cell_content_kind(cell.value, formula),
    }
    # Range previews used to carry the visible constant only in ``preview``
    # while their parallel ``cell_facts`` record contained just a coordinate
    # and content kind.  Consumers of the typed channel quite correctly read
    # that as "the value was not available".  Keep the two views separate, but
    # make the fact channel canonical as well.  In particular, do not use
    # truthiness here: 0, False, "" and None (an actual blank) are all facts.
    if role.values_accessible:
        fact.update(
            {
                "value": core.get("value"),
                "data_type": core.get("data_type", str(cell.data_type or "")),
                "number_format": core.get(
                    "number_format", str(cell.number_format or "General")
                ),
                "has_style": bool(core.get("has_style", cell.has_style)),
                "storage": core.get("storage"),
                "display": core.get("display"),
            }
        )
    if bool(cell.has_style):
        fact["style_id"] = int(cell.style_id or 0)
    formula_metadata = core.get("formula_metadata")
    if formula is not None or formula_metadata is not None:
        if role.values_accessible:
            fact["formula"] = formula
            if formula_metadata is not None:
                fact["formula_metadata"] = formula_metadata
            fact["calculation_status"] = core.get("calculation_status")
            if "calculated_value" in core:
                fact["calculated_value"] = core["calculated_value"]
        elif formula is not None:
            fact["formula_shape"] = formula_shape(formula)
    # Formula facts keep their formula/cache fields above.  The canonical
    # constant fields added above intentionally remain present for formulas;
    # normalize_cell_fact changes the public formula ``value`` to the saved
    # calculated value (or explicit unavailable) without a second workbook
    # read.
    return fact


def _openpyxl_style_fact(cell: Any) -> dict[str, Any]:
    border = getattr(cell, "border", None)
    alignment = getattr(cell, "alignment", None)

    def border_side(name: str) -> dict[str, Any] | None:
        side = getattr(border, name, None)
        style = str(getattr(side, "style", None) or "")
        if not style:
            return None
        return {
            "style": style,
            "color": _style_color_signature(getattr(side, "color", None)),
        }

    return {
        "font_color": _style_color_signature(
            getattr(getattr(cell, "font", None), "color", None)
        ),
        "fill_color": _style_color_signature(
            getattr(getattr(cell, "fill", None), "fgColor", None)
        ),
        "number_format": str(cell.number_format or ""),
        "border": {
            name: value
            for name in ("left", "right", "top", "bottom")
            if (value := border_side(name)) is not None
        },
        "alignment": {
            key: value
            for key, value in {
                "horizontal": getattr(alignment, "horizontal", None),
                "vertical": getattr(alignment, "vertical", None),
                "wrap_text": getattr(alignment, "wrap_text", None),
            }.items()
            if value not in (None, "", False)
        },
    }


def _a1_range(
    min_column: int,
    min_row: int,
    max_column: int,
    max_row: int,
) -> str:
    start = f"{get_column_letter(min_column)}{min_row}"
    end = f"{get_column_letter(max_column)}{max_row}"
    return start if start == end else f"{start}:{end}"


def _coalesced_style_runs(cell_facts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    from ..runtime.style_observation import coalesced_style_runs
    return coalesced_style_runs(cell_facts)


def _compact_style_catalog(catalog: Any) -> list[dict[str, Any]]:
    """Turn the style-id mapping into a stable list without dropping fields."""

    if not isinstance(catalog, dict):
        return []
    compact: list[dict[str, Any]] = []
    for raw_style_id, raw in sorted(
        catalog.items(),
        key=lambda item: (
            0,
            int(item[0]),
        )
        if str(item[0]).isdigit()
        else (1, str(item[0])),
    ):
        if not isinstance(raw, dict):
            continue
        compact.append(
            {
                "id": (
                    int(raw_style_id)
                    if str(raw_style_id).isdigit()
                    else raw_style_id
                ),
                **raw,
            }
        )
    return compact


def _compact_workbook_preview_for_model(preview: dict[str, Any]) -> dict[str, Any]:
    """Project a lossless but non-duplicative workbook page to the model."""

    facts = preview.pop("cell_facts", None)
    catalog = preview.pop("style_catalog", None)
    preview.pop("cell_facts_policy", None)
    if isinstance(facts, list):
        preview["cell_runs"] = _coalesced_style_runs(facts)
        preview["cell_facts_summary"] = {
            "source_cell_fact_count": len(facts),
            "cell_run_count": len(preview["cell_runs"]),
            "truncated": bool(preview.get("cell_facts_truncated")),
            "encoding": (
                "preview contains values/formulas; cell_runs losslessly group adjacent "
                "cells by content_kind and optional style_id"
            ),
        }
    compact_catalog = _compact_style_catalog(catalog)
    if compact_catalog:
        preview["styles"] = compact_catalog
    return preview


def _normalized_search_text(value: Any) -> str:
    return " ".join(str(value if value is not None else "").split()).casefold()


def _objective_search_text_variants(value: Any) -> list[tuple[str, str]]:
    """Return literal renderings of one cell value without semantic aliases."""

    rendered = [str(value if value is not None else "")]
    if isinstance(value, (datetime, date)):
        rendered.extend(
            value.strftime(pattern)
            for pattern in (
                "%Y-%m-%d",
                "%m/%d/%Y",
                "%m/%d/%y",
                "%b-%y",
                "%b %y",
                "%b-%Y",
                "%B-%y",
                "%B %Y",
            )
        )
    unique: dict[str, str] = {}
    for text in rendered:
        normalized = _normalized_search_text(text)
        if normalized:
            unique.setdefault(normalized, text)
    return [(text, normalized) for normalized, text in unique.items()]


def safe_find_workbook_cells(
    file_path: str | Path,
    queries: list[str],
    *,
    sheets: list[str] | None = None,
    match_mode: str = "contains",
    max_hits_per_query: int = 12,
    include_formulas: bool = False,
    offset: int = 0,
) -> dict[str, Any]:
    """Find model-supplied labels or period values without inferring targets."""

    path = Path(file_path)
    normalized_queries = [
        (str(query), _normalized_search_text(query))
        for query in queries
        if _normalized_search_text(query)
    ]
    if not normalized_queries:
        raise ValueError("queries must contain at least one non-empty value")
    mode = str(match_mode or "contains").strip().casefold()
    if mode not in {"exact", "contains"}:
        raise ValueError("match_mode must be exact or contains")
    per_query_limit = max(1, min(int(max_hits_per_query), 30))
    offset = int(offset)
    if offset < 0:
        raise ValueError("offset must be nonnegative")
    requested_sheets = [item for item in sheets or [] if isinstance(item, str) and item.strip()]
    matches: dict[str, list[dict[str, Any]]] = {
        original: [] for original, _normalized in normalized_queries
    }
    overflow: dict[str, bool] = {original: False for original in matches}
    totals: dict[str, int] = {original: 0 for original in matches}

    def selected_sheet_names(available: list[str]) -> tuple[list[str], list[str]]:
        if not requested_sheets:
            return list(available), []
        selected: list[str] = []
        missing: list[str] = []
        for requested in requested_sheets:
            exact = requested if requested in available else None
            folded = [name for name in available if name.casefold() == requested.casefold()]
            resolved = exact or (folded[0] if len(folded) == 1 else None)
            if resolved is None:
                missing.append(requested)
            elif resolved not in selected:
                selected.append(resolved)
        return selected, missing

    def observe(sheet_name: str, coordinate: str, value: Any, formula: str | None = None) -> None:
        candidate = formula if formula is not None else value
        if formula is not None and not include_formulas:
            return
        variants = _objective_search_text_variants(candidate)
        if not variants:
            return
        for original, wanted in normalized_queries:
            matched_text = next(
                (
                    text
                    for text, normalized in variants
                    if (
                        normalized == wanted
                        if mode == "exact"
                        else wanted in normalized
                    )
                ),
                None,
            )
            found = matched_text is not None
            bucket = matches[original]
            if not found:
                continue
            totals[original] += 1
            if totals[original] <= offset:
                continue
            if len(bucket) >= per_query_limit:
                overflow[original] = True
                continue
            bucket.append(
                {
                    "sheet": sheet_name,
                    "cell": coordinate,
                    "value": str(candidate)[:180],
                    "matched_text": str(matched_text)[:180],
                    "kind": "formula" if formula is not None else "value",
                }
            )

    missing_sheets: list[str] = []
    reader = "openpyxl_read_only"
    if is_large_workbook_package(path):
        reader = "streaming_ooxml"
        with StreamingWorkbook(path) as workbook:
            selected, missing_sheets = selected_sheet_names(list(workbook.sheet_names))
            for sheet_name in selected:
                for cell in workbook.iter_cells(sheet_name):
                    observe(sheet_name, cell.coordinate, cell.value, cell.formula)
    else:
        workbook = load_workbook(path, read_only=True, data_only=False, keep_links=False)
        try:
            selected, missing_sheets = selected_sheet_names(list(workbook.sheetnames))
            for sheet_name in selected:
                worksheet = workbook[sheet_name]
                # ReadOnlyWorksheet.iter_rows() otherwise trusts the XML
                # ``<dimension>`` and may enumerate a fictitious million-row
                # by sixteen-thousand-column rectangle.  Resetting dimensions
                # lets the existing openpyxl streaming parser follow stored
                # rows/cells while preserving its date and shared-string
                # semantics.
                worksheet.reset_dimensions()
                for row in worksheet.iter_rows():
                    for cell in row:
                        coordinate = getattr(cell, "coordinate", None)
                        if not coordinate:
                            continue
                        formula = _openpyxl_formula_text(cell)
                        observe(sheet_name, str(coordinate), cell.value, formula)
        finally:
            workbook.close()

    return {
        "path": path.name,
        "match_mode": mode,
        "include_formulas": bool(include_formulas),
        "results": [
            {
                "query": original,
                "matches": matches[original],
                "truncated": overflow[original],
                **({
                    "offset": offset,
                    "total_matches": totals[original],
                    "next_offset": offset + len(matches[original]) if overflow[original] else None,
                } if offset or overflow[original] else {}),
            }
            for original, _normalized in normalized_queries
        ],
        "missing_sheets": missing_sheets,
        "reader": reader,
        "authority": "exact cell search results only; no target or write-scope inference",
    }


def _streaming_sheet_extent(workbook: StreamingWorkbook, sheet_name: str) -> tuple[int, int]:
    extent = workbook.actual_sheet_extent(sheet_name)
    return int(extent["max_row"]), int(extent["max_column"])


def _openpyxl_sheet_extent(worksheet: Any, declared_dimension: str | None) -> dict[str, Any]:
    """Collect exact stored/content/style/merge bounds from a loaded worksheet."""

    # openpyxl materializes an empty anchor cell for some merged ranges even
    # when no <c> record exists in the XLSX worksheet XML.  The merge itself
    # is reported separately below; do not misreport that synthetic empty
    # anchor as a stored cell.  A non-empty or styled anchor remains a cell
    # fact and is kept.
    merged_anchor_coordinates = {
        (range_boundaries(str(merged))[1], range_boundaries(str(merged))[0])
        for merged in worksheet.merged_cells.ranges
    }
    cells = [
        cell for cell in worksheet._cells.values()
        if not isinstance(cell, MergedCell)
        and not (
            (cell.row, cell.column) in merged_anchor_coordinates
            and cell.value is None
            and int(cell.style_id or 0) == 0
        )
    ]

    def bounds(coordinates):
        values = list(coordinates)
        if not values:
            return None
        rows = [int(item[0]) for item in values]
        columns = [int(item[1]) for item in values]
        return min(rows), min(columns), max(rows), max(columns)

    def a1(value):
        if value is None:
            return None
        min_row, min_column, max_row, max_column = value
        start = f"{get_column_letter(min_column)}{min_row}"
        end = f"{get_column_letter(max_column)}{max_row}"
        return start if start == end else f"{start}:{end}"

    stored_bounds = bounds((cell.row, cell.column) for cell in cells)
    content_bounds = bounds(
        (cell.row, cell.column) for cell in cells if cell.value is not None
    )
    style_bounds = bounds(
        (cell.row, cell.column) for cell in cells if int(cell.style_id or 0) != 0
    )
    merge_bounds = []
    merge_sample = []
    for merged in worksheet.merged_cells.ranges:
        min_column, min_row, max_column, max_row = range_boundaries(str(merged))
        merge_bounds.append((min_row, min_column, max_row, max_column))
        if len(merge_sample) < 12:
            merge_sample.append(str(merged))
    merged_extent = None
    if merge_bounds:
        merged_extent = (
            min(item[0] for item in merge_bounds),
            min(item[1] for item in merge_bounds),
            max(item[2] for item in merge_bounds),
            max(item[3] for item in merge_bounds),
        )
    max_row = max(
        stored_bounds[2] if stored_bounds else 0,
        merged_extent[2] if merged_extent else 0,
    )
    max_column = max(
        stored_bounds[3] if stored_bounds else 0,
        merged_extent[3] if merged_extent else 0,
    )
    return {
        "max_row": max_row,
        "max_column": max_column,
        "worksheet_dimension": declared_dimension,
        "stored_cell_range": a1(stored_bounds),
        "content_used_range": a1(content_bounds),
        "style_used_range": a1(style_bounds),
        "merge_range_extent": a1(merged_extent),
        "merged_range_count": len(merge_bounds),
        "merged_ranges_sample": merge_sample,
        "stored_cell_count": len(cells),
        "content_cell_count": sum(1 for cell in cells if cell.value is not None),
        "styled_cell_count": sum(
            1 for cell in cells if int(cell.style_id or 0) != 0
        ),
        "formula_cell_count": sum(
            1 for cell in cells if _openpyxl_formula_text(cell) is not None
        ),
        "cell_scan_truncated": False,
        "extent_source": "complete_openpyxl_cell_records_and_merged_ranges",
    }


def _declared_sheet_dimension(path: Path, sheet_name: str) -> str | None:
    with StreamingWorkbook(path) as workbook:
        if sheet_name not in workbook.sheet_names:
            raise KeyError(sheet_name)
        return workbook.worksheet_dimension(sheet_name)


def _visible_cell_value(value: Any, formula: str | None, role: SheetRole) -> Any:
    if role.values_accessible:
        metadata = structured_formula(value)
        if metadata is not None:
            return metadata
        return formula if formula is not None else (None if value is None else str(value))
    if value is None and formula is None:
        return None
    if formula is not None:
        return {"kind": "formula", "shape": formula_shape(formula)}
    return {"kind": "value_masked"}


def _returned_a1_range(window: dict[str, Any]) -> str | None:
    if not window["returned_row_count"] or not window["returned_column_count"]:
        return None
    return (
        f"{get_column_letter(int(window['returned_start_column']))}"
        f"{int(window['returned_start_row'])}:"
        f"{get_column_letter(int(window['returned_end_column']))}"
        f"{int(window['returned_end_row'])}"
    )


def _window_continuation_ranges(
    sheet_name: str, window: dict[str, Any]
) -> list[dict[str, str]]:
    """Encode unread coordinate rectangles using the existing range ABI."""

    result: list[dict[str, str]] = []
    for bounds in window.get("remaining_rectangles") or []:
        if not isinstance(bounds, dict):
            continue
        try:
            start_row = int(bounds["start_row"])
            start_column = int(bounds["start_column"])
            end_row = int(bounds["end_row"])
            end_column = int(bounds["end_column"])
        except (KeyError, TypeError, ValueError):
            continue
        if start_row > end_row or start_column > end_column:
            continue
        start = f"{get_column_letter(start_column)}{start_row}"
        end = f"{get_column_letter(end_column)}{end_row}"
        result.append(
            {"sheet": sheet_name, "range": start if start == end else f"{start}:{end}"}
        )
    return result


def _unread_rectangle_bounds(
    *,
    start_row: int,
    start_column: int,
    end_row: int,
    end_column: int,
    returned_end_row: int | None,
    returned_end_column: int | None,
) -> list[dict[str, int]]:
    """Return a disjoint rectangle cover of the requested unread remainder."""

    if returned_end_row is None or returned_end_column is None:
        return [{
            "start_row": start_row,
            "start_column": start_column,
            "end_row": end_row,
            "end_column": end_column,
        }]
    rectangles: list[dict[str, int]] = []
    if returned_end_column < end_column:
        rectangles.append({
            "start_row": start_row,
            "start_column": returned_end_column + 1,
            "end_row": returned_end_row,
            "end_column": end_column,
        })
    if returned_end_row < end_row:
        rectangles.append({
            "start_row": returned_end_row + 1,
            "start_column": start_column,
            "end_row": end_row,
            "end_column": end_column,
        })
    return rectangles


def _resolve_workspace_path(path: str, workspace_root: str | Path) -> Path | None:
    """Resolve public workspace paths, including SDK-style /workspace aliases."""
    if not path:
        return None
    root = Path(workspace_root).resolve()
    # Do not strip a path before resolution: leading/trailing whitespace can
    # be part of a legitimate Windows filename.  Callers that want a human
    # convenience alias must pass that alias explicitly; no filename is
    # silently renamed or redirected to ``input.xlsx``.
    raw = str(path)
    normalized = raw.replace("\\", "/")
    alias_relative: str | None = None
    for prefix in ("workspace://", "workspace:/", "/workspace/"):
        if normalized.startswith(prefix):
            alias_relative = normalized[len(prefix) :]
            break
    if normalized == "/workspace" or normalized == "workspace:":
        alias_relative = ""
    if alias_relative is not None:
        candidate = (root / alias_relative).resolve()
    else:
        raw_path = Path(raw)
        candidate = raw_path.resolve() if raw_path.is_absolute() else (root / raw_path).resolve()
    try:
        candidate.relative_to(root)
    except Exception:
        return None
    return candidate


@_versioned_workbook_reader
def safe_workbook_sheet_preview(
    file_path: str | Path,
    sheet_name: str,
    *,
    rows: int = 8,
    cols: int = 12,
    start_row: int = 1,
    start_col: int = 1,
    sheet_role: SheetRole | None = None,
    include_cell_facts: bool | None = None,
    evidence_store: WorkbookEvidenceStore | None = None,
    geometry_cell_budget: int | None = None,
    exact_requested_rectangle: bool = False,
    auto_complete_small: bool = False,
    _identity_signature: tuple[int, int, int, int, str] | None = None,
) -> dict[str, Any]:
    """Return one explicit workbook page within a shared inspection budget."""

    path = Path(file_path)
    role = sheet_role or _unrestricted_product_sheet_role(sheet_name)
    large_workbook = is_large_workbook_package(path)
    fact_store = evidence_store or WorkbookEvidenceStore()
    if large_workbook:
        with StreamingWorkbook(path) as workbook:
            if sheet_name not in workbook.sheet_names:
                raise KeyError(sheet_name)
            actual_extent = fact_store.cached_sheet_extent(
                path,
                sheet_name,
                mode="streaming_ooxml_extent_v1",
                identity_signature=_identity_signature,
                compute=lambda: workbook.actual_sheet_extent(sheet_name),
            )
            max_row = int(actual_extent["max_row"])
            max_column = int(actual_extent["max_column"])
            if auto_complete_small and not exact_requested_rectangle and max_row and max_column and max_row * max_column <= min(_MAX_RANGE_BATCH_CELLS, int(geometry_cell_budget or _MAX_RANGE_BATCH_CELLS)):
                rows, cols = max_row, max_column
            window = _bounded_preview_window(
                total_rows=max_row,
                total_columns=max_column,
                start_row=start_row,
                start_column=start_col,
                rows=rows,
                columns=cols,
                geometry_cell_budget=geometry_cell_budget,
                exact_requested_rectangle=exact_requested_rectangle,
            )
            cell_fact_limit = (
                max(1, min(_MAX_RANGE_BATCH_CELLS, int(geometry_cell_budget)))
                if geometry_cell_budget is not None
                else _MAX_CELL_FACTS
            )
            cell_facts_enabled = (
                bool(include_cell_facts)
                if include_cell_facts is not None
                else not bool(window["truncated"])
            )
            returned_rows = int(window["returned_row_count"])
            returned_columns = int(window["returned_column_count"])
            preview: list[list[Any]] = [
                [None for _column in range(returned_columns)]
                for _row in range(returned_rows)
            ]
            cell_facts: list[dict[str, Any]] = []
            cell_facts_truncated = False
            if returned_rows and returned_columns:
                row_start = int(window["returned_start_row"])
                row_end = int(window["returned_end_row"])
                column_start = int(window["returned_start_column"])
                column_end = int(window["returned_end_column"])
                for cell in workbook.iter_cells(sheet_name):
                    if cell.row > row_end:
                        break
                    if not (row_start <= cell.row <= row_end):
                        continue
                    if not (column_start <= cell.column <= column_end):
                        continue
                    preview[cell.row - row_start][cell.column - column_start] = _visible_cell_value(
                        cell.value,
                        cell.formula,
                        role,
                    )
                    if cell_facts_enabled and (
                        include_cell_facts is not None
                        or cell.semantic_value is not None
                        or cell.formula is not None
                        or int(cell.style_id or 0) != 0
                    ):
                        if len(cell_facts) >= cell_fact_limit:
                            cell_facts_truncated = True
                            continue
                        core_fact = _basic_stream_fact(
                            cell,
                            workbook.number_format(cell.style_id),
                            date_system=workbook.date_system,
                        )
                        # _basic_stream_fact is the one canonical streaming
                        # reader.  Do not reconstruct a sparse, incompatible
                        # fact shape here; only add streaming-only style
                        # provenance and formula-shape redaction.
                        fact: dict[str, Any] = {
                            "cell": cell.coordinate,
                            **core_fact,
                            "content_kind": _cell_content_kind(
                                cell.value,
                                cell.formula,
                            ),
                        }
                        if cell.formula is not None or int(cell.style_id or 0) != 0:
                            fact.update(
                                {
                                    "style_id": int(cell.style_id or 0),
                                    "style_detail": (
                                        "font/fill unavailable in streaming reader"
                                    ),
                                }
                            )
                        if cell.formula is not None:
                            if role.values_accessible:
                                fact["formula"] = cell.formula
                                fact["calculation_status"] = core_fact.get(
                                    "calculation_status"
                                )
                                if "calculated_value" in core_fact:
                                    fact["calculated_value"] = core_fact[
                                        "calculated_value"
                                    ]
                            else:
                                fact.pop("value", None)
                                fact.pop("storage", None)
                                fact.pop("calculated_value", None)
                                fact["value_available"] = False
                                fact["formula_shape"] = formula_shape(cell.formula)
                        cell_facts.append(
                            _project_cell_fact_access_shared(
                                fact,
                                values_accessible=role.values_accessible,
                            )
                        )
                # An explicitly requested fact range has a rectangular
                # contract.  Streaming OOXML only contains materialized cells,
                # so fill the bounded returned coordinates with canonical
                # blank facts.  The safety budget remains authoritative: a
                # larger request is marked truncated rather than pretending
                # that every coordinate was inspected.
                if cell_facts_enabled and include_cell_facts is True:
                    observed = {
                        str(item.get("cell") or "").upper(): item
                        for item in cell_facts
                        if isinstance(item, dict) and item.get("cell")
                    }
                    rectangular: list[dict[str, Any]] = []
                    for row in range(row_start, row_end + 1):
                        for column in range(column_start, column_end + 1):
                            coordinate = f"{get_column_letter(column)}{row}"
                            item = observed.get(coordinate)
                            if item is None:
                                item = {
                                    "cell": coordinate,
                                    "content_kind": "blank",
                                    "value": None,
                                    "data_type": "",
                                    "number_format": "General",
                                    "has_style": False,
                                    "value_available": True,
                                    "calculation_status": "constant",
                                    "source": "streaming_ooxml",
                                }
                            rectangular.append(item)
                            if len(rectangular) >= cell_fact_limit:
                                if row < row_end or column < column_end:
                                    cell_facts_truncated = True
                                break
                        if len(rectangular) >= cell_fact_limit:
                            break
                    cell_facts = rectangular
            if cell_facts_enabled:
                # Keep the low-level preview helper itself canonical, not
                # only the later MCP projection.  This prevents internal
                # callers (including candidate observe) from seeing formula
                # text as a value or a constant as unavailable.
                cell_facts = [
                    _project_cell_fact_access_shared(
                        _normalize_cell_fact_shared(item),
                        values_accessible=role.values_accessible,
                    )
                    for item in cell_facts
                ]
            result = {
                "sheet": sheet_name,
                "sheet_role": role.role,
                "values_accessible": role.values_accessible,
                "max_row": max_row,
                "max_column": max_column,
                "worksheet_dimension": workbook.worksheet_dimension(sheet_name),
                "content_used_range": actual_extent.get("content_used_range"),
                "stored_cell_range": actual_extent.get("stored_cell_range"),
                "style_used_range": actual_extent.get("style_used_range"),
                "merge_range_extent": actual_extent.get("merge_range_extent"),
                "merged_range_count": actual_extent.get("merged_range_count", 0),
                "merged_ranges_sample": actual_extent.get("merged_ranges_sample", []),
                "cell_scan_truncated": actual_extent.get("cell_scan_truncated", False),
                "returned_range": _returned_a1_range(window),
                "preview": preview,
                "coordinate_axes": {
                    "rows": list(
                        range(
                            int(window["returned_start_row"]),
                            int(window["returned_start_row"]) + returned_rows,
                        )
                    ),
                    "columns": [
                        get_column_letter(
                            int(window["returned_start_column"]) + offset
                        )
                        for offset in range(returned_columns)
                    ],
                },
                "window": window,
                "reader": "streaming_ooxml",
                "continuation_ranges": _window_continuation_ranges(
                    sheet_name, window
                ),
            }
            if cell_facts_enabled:
                result.update(
                    {
                        "cell_facts": cell_facts,
                        "cell_facts_truncated": cell_facts_truncated,
                        "cell_facts_policy": (
                            "sparse nonblank, formula, and styled-cell facts, including styled blanks, "
                            "for the returned range; ordinary blanks remain visible in the coordinate-indexed "
                            "preview; values obey sheet-role access"
                        ),
                        "cell_facts_mode": (
                            "explicit" if include_cell_facts is not None else "automatic_complete_page"
                        ),
                    }
                )
            if role.values_accessible and result.get("cell_facts"):
                result["cell_facts"] = [_normalize_cell_fact_shared(fact) for fact in
                    fact_store.overlay_preview_calculation(path, sheet_name, result["cell_facts"])]
            return result

    workbook = load_workbook(path, data_only=False, keep_links=False)
    formula_anomaly_scan: dict[str, Any] = {
        "applicable": False,
        "reason": "scan_not_completed",
        "advisories": [],
        "policy": "advisory_only",
    }
    try:
        if sheet_name not in workbook.sheetnames:
            raise KeyError(sheet_name)
        worksheet = workbook[sheet_name]
        declared_dimension = _declared_sheet_dimension(path, sheet_name)
        actual_extent = fact_store.cached_sheet_extent(
            path,
            sheet_name,
            mode="openpyxl_cell_records_v1",
            identity_signature=_identity_signature,
            compute=lambda: _openpyxl_sheet_extent(worksheet, declared_dimension),
        )
        max_row = int(actual_extent["max_row"])
        max_column = int(actual_extent["max_column"])
        if auto_complete_small and not exact_requested_rectangle and max_row and max_column and max_row * max_column <= min(_MAX_RANGE_BATCH_CELLS, int(geometry_cell_budget or _MAX_RANGE_BATCH_CELLS)):
            rows, cols = max_row, max_column
        window = _bounded_preview_window(
            total_rows=max_row,
            total_columns=max_column,
            start_row=start_row,
            start_column=start_col,
            rows=rows,
            columns=cols,
            geometry_cell_budget=geometry_cell_budget,
            exact_requested_rectangle=exact_requested_rectangle,
        )
        cell_fact_limit = (
            max(1, min(_MAX_RANGE_BATCH_CELLS, int(geometry_cell_budget)))
            if geometry_cell_budget is not None
            else _MAX_CELL_FACTS
        )
        cell_facts_enabled = (
            bool(include_cell_facts)
            if include_cell_facts is not None
            else not bool(window["truncated"])
        )
        formula_cache = (
            fact_store._formula_cache_index(path)
            if cell_facts_enabled and not large_workbook
            else None
        )
        preview: list[list[Any]] = []
        cell_facts: list[dict[str, Any]] = []
        primary_cell_facts: list[dict[str, Any]] = []
        secondary_cell_facts: list[dict[str, Any]] = []
        style_catalog: dict[str, dict[str, Any]] = {}
        cell_facts_truncated = False
        returned_rows = int(window["returned_row_count"])
        returned_columns = int(window["returned_column_count"])
        if returned_rows and returned_columns:
            for row in worksheet.iter_rows(
                min_row=int(window["returned_start_row"]),
                max_row=int(window["returned_end_row"]),
                min_col=int(window["returned_start_column"]),
                max_col=int(window["returned_end_column"]),
            ):
                values: list[Any] = []
                for cell in row:
                    value = cell.value
                    formula = _openpyxl_formula_text(cell)
                    values.append(_visible_cell_value(value, formula, role))
                    if cell_facts_enabled:
                        cache_record = formula_cache.cells.get(
                            (worksheet.title.casefold(), str(cell.coordinate).upper())
                        ) if formula_cache is not None else None
                        fact = _openpyxl_cell_fact(
                            cell,
                            role,
                            cached_value=(cache_record.value if cache_record else None),
                            cache_present=(cache_record.present if cache_record else False),
                            cache_value_present=(
                                cache_record.value_present if cache_record else False
                            ),
                            cache_data_type=(
                                cache_record.data_type if cache_record else None
                            ),
                        )
                        if (
                            include_cell_facts is not None
                            or formula is not None
                            or bool(cell.has_style)
                        ):
                            primary_cell_facts.append(fact)
                            if bool(cell.has_style):
                                style_catalog[str(int(cell.style_id or 0))] = (
                                    _openpyxl_style_fact(cell)
                                )
                        elif value is not None:
                            # Constants belong to the same canonical channel
                            # as formulas and styled cells.  The old hand-made
                            # two-field record caused ranges to disagree with
                            # cells/facts.range about value availability.
                            secondary_cell_facts.append(fact)
                preview.append(values)
        if cell_facts_enabled:
            prioritized_facts = primary_cell_facts + secondary_cell_facts
            cell_facts_truncated = len(prioritized_facts) > cell_fact_limit
            cell_facts = [
                _project_cell_fact_access_shared(
                    _normalize_cell_fact_shared(item),
                    values_accessible=role.values_accessible,
                )
                for item in prioritized_facts[:cell_fact_limit]
            ]
        result = {
            "sheet": sheet_name,
            "sheet_role": role.role,
            "values_accessible": role.values_accessible,
            "max_row": max_row,
            "max_column": max_column,
            "worksheet_dimension": actual_extent.get("worksheet_dimension"),
            "content_used_range": actual_extent.get("content_used_range"),
            "stored_cell_range": actual_extent.get("stored_cell_range"),
            "style_used_range": actual_extent.get("style_used_range"),
            "merge_range_extent": actual_extent.get("merge_range_extent"),
            "merged_range_count": actual_extent.get("merged_range_count", 0),
            "merged_ranges_sample": actual_extent.get("merged_ranges_sample", []),
            "cell_scan_truncated": actual_extent.get("cell_scan_truncated", False),
            "returned_range": _returned_a1_range(window),
            "preview": preview,
            "coordinate_axes": {
                "rows": list(
                    range(
                        int(window["returned_start_row"]),
                        int(window["returned_start_row"]) + returned_rows,
                    )
                ),
                "columns": [
                    get_column_letter(
                        int(window["returned_start_column"]) + offset
                    )
                    for offset in range(returned_columns)
                ],
            },
            "window": window,
            "reader": "openpyxl",
            "continuation_ranges": _window_continuation_ranges(
                sheet_name, window
            ),
        }
        if cell_facts_enabled:
            result.update(
                {
                    "cell_facts": cell_facts,
                    "cell_facts_truncated": cell_facts_truncated,
                    "cell_facts_policy": (
                        "sparse nonblank, formula, and styled-cell facts, including styled blanks, "
                        "for the returned range; ordinary blanks remain visible in the coordinate-indexed "
                        "preview; values obey sheet-role access"
                    ),
                    "cell_facts_mode": (
                        "explicit" if include_cell_facts is not None else "automatic_complete_page"
                    ),
                    **({"style_catalog": style_catalog} if style_catalog else {}),
                }
            )
        if role.values_accessible and result.get("cell_facts"):
            result["cell_facts"] = [_normalize_cell_fact_shared(fact) for fact in
                fact_store.overlay_preview_calculation(path, sheet_name, result["cell_facts"])]
        return result
    finally:
        workbook.close()


@_versioned_workbook_reader
def safe_workbook_ranges_preview(
    file_path: str | Path,
    range_requests: list[dict[str, Any]],
    *,
    sheet_role_resolver: Callable[[str], SheetRole] | None = None,
    evidence_store: WorkbookEvidenceStore | None = None,
    _identity_signature: tuple[int, int, int, int, str] | None = None,
) -> dict[str, Any]:
    """Inspect several model-chosen exact ranges under one shared cell budget."""

    if not range_requests:
        raise ValueError("at least one range is required")
    if len(range_requests) > _MAX_RANGE_BATCH_ITEMS:
        raise ValueError(f"at most {_MAX_RANGE_BATCH_ITEMS} ranges are allowed")
    resolve_role = sheet_role_resolver or _unrestricted_product_sheet_role
    remaining_cells = _MAX_RANGE_BATCH_CELLS
    results: list[dict[str, Any]] = []
    for request_index, item in enumerate(range_requests):
        if not isinstance(item, dict):
            raise ValueError("each range request must be an object")
        sheet_name = item.get("sheet")
        requested_range = item.get("range")
        if not isinstance(sheet_name, str) or not isinstance(requested_range, str):
            raise ValueError("each range request requires string sheet and range")
        if not sheet_name or not requested_range:
            raise ValueError("each range request requires sheet and range")
        try:
            min_col, min_row, max_col, max_row = range_boundaries(requested_range)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"invalid A1 range {requested_range!r}") from exc
        requested_rows = max_row - min_row + 1
        requested_columns = max_col - min_col + 1
        if remaining_cells <= 0:
            results.append({
                "request_index": request_index,
                "sheet": sheet_name,
                "requested_range": requested_range,
                "range_complete": False,
                "returned_range": None,
                "preview": [],
                "cell_facts": [],
                "window": {
                    "scope": "requested_range",
                    "requested_start_row": min_row,
                    "requested_start_column": min_col,
                    "requested_rows": requested_rows,
                    "requested_columns": requested_columns,
                    "requested_end_row": max_row,
                    "requested_end_column": max_col,
                    "returned_start_row": min_row,
                    "returned_start_column": min_col,
                    "returned_end_row": None,
                    "returned_end_column": None,
                    "returned_row_count": 0,
                    "returned_column_count": 0,
                    "returned_cell_count": 0,
                    "request_clamped_by_safety_budget": True,
                    "has_more_rows": True,
                    "has_more_columns": True,
                    "truncated": True,
                    "next_start_row": min_row,
                    "next_start_column": None,
                    "remaining_rectangles": [{
                        "start_row": min_row,
                        "start_column": min_col,
                        "end_row": max_row,
                        "end_column": max_col,
                    }],
                    "safety_budget": {"max_rows": None, "max_columns": None, "max_cells": _MAX_RANGE_BATCH_CELLS},
                },
                "requested_range_bounds": {
                    "start_row": min_row,
                    "start_col": min_col,
                    "end_row": max_row,
                    "end_col": max_col,
                    "continuation_policy": "query this range again after splitting it into smaller rectangles; the shared request budget was exhausted before this item was read",
                },
                "continuation_ranges": [{
                    "sheet": sheet_name,
                    "range": requested_range,
                }],
            })
            continue
        returned_columns_budget = min(requested_columns, remaining_cells)
        returned_rows_budget = min(requested_rows, max(1, remaining_cells // max(1, returned_columns_budget)))
        include_facts = (
            bool(item["include_cell_facts"])
            if "include_cell_facts" in item
            else True
        )
        preview = safe_workbook_sheet_preview(
            file_path,
            sheet_name,
            rows=returned_rows_budget,
            cols=returned_columns_budget,
            start_row=min_row,
            start_col=min_col,
            sheet_role=resolve_role(sheet_name),
            include_cell_facts=include_facts,
            evidence_store=evidence_store,
            geometry_cell_budget=remaining_cells,
            exact_requested_rectangle=True,
        )
        returned_cells = int(preview.get("window", {}).get("returned_cell_count") or 0)
        remaining_cells -= returned_cells
        returned_end_row = preview.get("window", {}).get("returned_end_row")
        returned_end_column = preview.get("window", {}).get("returned_end_column")
        range_complete = bool(
            returned_end_row is not None
            and returned_end_column is not None
            and int(returned_end_row) >= max_row
            and int(returned_end_column) >= max_col
        )
        preview["requested_range"] = requested_range
        preview["request_index"] = request_index
        preview["range_complete"] = range_complete
        # A sheet preview describes the remainder of the sheet. An explicit
        # A1 request describes only that rectangle: rows elsewhere in the file
        # must not turn a fully delivered request into a fake continuation.
        window = preview.get("window", {})
        more_rows = returned_end_row is not None and int(returned_end_row) < max_row
        more_columns = returned_end_column is not None and int(returned_end_column) < max_col
        window.update(
            scope="requested_range",
            requested_rows=requested_rows,
            requested_columns=requested_columns,
            requested_end_row=max_row,
            requested_end_column=max_col,
            request_clamped_by_safety_budget=bool(
                returned_rows_budget < requested_rows or returned_columns_budget < requested_columns),
            has_more_rows=bool(more_rows),
            has_more_columns=bool(more_columns),
            truncated=not range_complete,
            next_start_row=(
                int(returned_end_row) + 1
                if more_rows and not more_columns
                else None
            ),
            next_start_column=(
                int(returned_end_column) + 1
                if more_columns and not more_rows
                else None
            ),
        )
        window["remaining_rectangles"] = _unread_rectangle_bounds(
            start_row=min_row,
            start_column=min_col,
            end_row=max_row,
            end_column=max_col,
            returned_end_row=(
                int(returned_end_row) if returned_end_row is not None else None
            ),
            returned_end_column=(
                int(returned_end_column)
                if returned_end_column is not None
                else None
            ),
        )
        preview["continuation_ranges"] = _window_continuation_ranges(
            sheet_name, window
        )
        if not range_complete:
            preview["requested_range_bounds"] = {
                "start_row": min_row,
                "start_col": min_col,
                "end_row": max_row,
                "end_col": max_col,
                "continuation_ranges": deepcopy(
                    preview["continuation_ranges"]
                ),
                "continuation_policy": (
                    "split the unreturned rows or columns into another explicit range"
                ),
            }
        results.append(preview)
    return {
        "ranges": results,
        "requested_range_count": len(range_requests),
        "returned_range_count": len(results),
        "returned_cell_count": _MAX_RANGE_BATCH_CELLS - remaining_cells,
        "batch_truncated": bool(
            len(results) < len(range_requests)
            or any(not bool(item.get("range_complete")) for item in results)
        ),
        "batch_budget": {
            "max_ranges": _MAX_RANGE_BATCH_ITEMS,
            "max_cells": _MAX_RANGE_BATCH_CELLS,
        },
    }


@_versioned_workbook_reader
def safe_workbook_summary(
    file_path: str | Path,
    *,
    sheet_role_resolver: Callable[[str], SheetRole] | None = None,
    include_structural_diagnostics: bool = False,
    evidence_store: WorkbookEvidenceStore | None = None,
    _identity_signature: tuple[int, int, int, int, str] | None = None,
) -> dict[str, Any]:
    """Summarize workbook shapes without materializing large worksheets."""

    path = Path(file_path)
    fact_store = evidence_store or WorkbookEvidenceStore()
    resolve_role = sheet_role_resolver or _unrestricted_product_sheet_role
    sheets: list[dict[str, Any]] = []
    if is_large_workbook_package(path):
        with StreamingWorkbook(path) as workbook:
            for sheet_name in workbook.sheet_names:
                role = resolve_role(sheet_name)
                extent = fact_store.cached_sheet_extent(
                    path,
                    sheet_name,
                    mode="streaming_ooxml_extent_v1",
                    identity_signature=_identity_signature,
                    compute=lambda sheet_name=sheet_name: workbook.actual_sheet_extent(
                        sheet_name
                    ),
                )
                stats = workbook.sheet_stats(sheet_name, extent=extent)
                sheets.append(
                    {
                        "sheet": sheet_name,
                        "sheet_role": role.role,
                        "values_accessible": role.values_accessible,
                        "max_row": extent["max_row"],
                        "max_column": extent["max_column"],
                        "dimension": stats.get("worksheet_dimension"),
                        "worksheet_dimension": stats.get("worksheet_dimension"),
                        "used_range": extent.get("content_used_range"),
                        "content_used_range": extent["content_used_range"],
                        "stored_cell_range": extent["stored_cell_range"],
                        "style_used_range": extent["style_used_range"],
                        "merge_range_extent": extent.get("merge_range_extent"),
                        "merged_range_count": extent.get("merged_range_count", 0),
                        "merged_ranges_sample": extent.get("merged_ranges_sample", []),
                        "extent_source": extent.get("extent_source"),
                        "instantiated_cell_count": extent["stored_cell_count"],
                        "cell_scan_truncated": extent["cell_scan_truncated"],
                        "formula_cells": stats.get("formula_cell_count"),
                        "structure_scan": "streaming_summary",
                    }
                )
        return {"path": path.name, "sheets": sheets, "reader": "streaming_ooxml"}

    workbook = load_workbook(path, data_only=False, keep_links=False)
    try:
        for worksheet in workbook.worksheets:
            role = resolve_role(worksheet.title)
            declared_dimension = _declared_sheet_dimension(path, worksheet.title)
            extent = fact_store.cached_sheet_extent(
                path,
                worksheet.title,
                mode="openpyxl_cell_records_v1",
                identity_signature=_identity_signature,
                compute=lambda worksheet=worksheet, declared_dimension=declared_dimension: (
                    _openpyxl_sheet_extent(worksheet, declared_dimension)
                ),
            )
            structure = compact_sheet_structure(
                worksheet,
                include_diagnostics=include_structural_diagnostics,
            )
            sheets.append(
                {
                    "sheet": worksheet.title,
                    "sheet_role": role.role,
                    "values_accessible": role.values_accessible,
                    "max_row": int(extent["max_row"]),
                    "max_column": int(extent["max_column"]),
                    "dimension": extent.get("worksheet_dimension"),
                    "worksheet_dimension": extent.get("worksheet_dimension"),
                    "content_used_range": extent.get("content_used_range"),
                    "stored_cell_range": extent.get("stored_cell_range"),
                    "style_used_range": extent.get("style_used_range"),
                    "merge_range_extent": extent.get("merge_range_extent"),
                    "merged_range_count": extent.get("merged_range_count", 0),
                    "merged_ranges_sample": extent.get("merged_ranges_sample", []),
                    "cell_scan_truncated": extent.get("cell_scan_truncated", False),
                    "used_range": structure.get("content_used_range"),
                    "nonempty_cells": structure.get("nonempty_cell_count"),
                    "formula_cells": structure.get("formula_cell_count"),
                    **(
                        {"formula_frontiers": structure["formula_frontiers"]}
                        if structure.get("formula_frontiers")
                        else {}
                    ),
                    **(
                        {"formula_outliers": structure["formula_outliers"]}
                        if structure.get("formula_outliers")
                        else {}
                    ),
                    **(
                        {
                            "font_color_by_content_kind": structure[
                                "font_color_by_content_kind"
                            ]
                        }
                        if structure.get("font_color_by_content_kind")
                        else {}
                    ),
                }
            )
        formula_anomaly_scan = (
            _formula_anomaly_advisories(workbook, workbook)
            if include_structural_diagnostics
            else {}
        )
    finally:
        workbook.close()
    result = {
        "path": path.name,
        "sheets": sheets,
        "reader": "openpyxl",
        "summary_policy": "objective workbook inventory; inspect exact sheets and ranges on demand",
    }
    if include_structural_diagnostics:
        result["structure_signal_policy"] = (
            "formula frontiers, outliers, repeated operands, and dependency impact are public "
            "structural facts for inspection, not write authorization or proof of an error"
        )
    if formula_anomaly_scan.get("advisories"):
        result["formula_anomaly_scan"] = formula_anomaly_scan
    return result


def safe_workbook_formula_cells(
    file_path: str | Path,
    sheet_name: str,
    *,
    limit: int = 40,
    start_row: int = 1,
    start_col: int = 1,
    sheet_role: SheetRole | None = None,
) -> dict[str, Any]:
    """Return a pageable formula listing with a bounded large-workbook reader."""

    path = Path(file_path)
    role = sheet_role or _unrestricted_product_sheet_role(sheet_name)
    bounded_limit = max(1, min(int(limit), 200))
    row_start = _positive_int(start_row, 1)
    column_start = _positive_int(start_col, 1)
    formulas: list[dict[str, Any]] = []
    next_coordinate: tuple[int, int] | None = None

    def append_formula(
        *,
        row: int,
        column: int,
        coordinate: str,
        formula: str,
        array_range: str | None = None,
    ) -> bool:
        nonlocal next_coordinate
        if row < row_start or (row == row_start and column < column_start):
            return False
        if len(formulas) >= bounded_limit:
            next_coordinate = (row, column)
            return True
        formulas.append(
            {
                "cell": coordinate,
                **({"array_range": array_range} if array_range else {}),
                **(
                    {"formula": formula}
                    if role.values_accessible
                    else {
                        "formula_shape": formula_shape(formula),
                        "value_masked": True,
                    }
                ),
            }
        )
        return False

    if is_large_workbook_package(path):
        with StreamingWorkbook(path) as workbook:
            if sheet_name not in workbook.sheet_names:
                raise KeyError(sheet_name)
            max_row, max_column = _streaming_sheet_extent(workbook, sheet_name)
            for cell in workbook.iter_cells(sheet_name):
                if cell.formula is None:
                    continue
                if append_formula(
                    row=cell.row,
                    column=cell.column,
                    coordinate=cell.coordinate,
                    formula=cell.formula,
                    array_range=(
                        cell.formula_range
                        if cell.formula_type == "array"
                        else None
                    ),
                ):
                    break
        reader = "streaming_ooxml"
    else:
        workbook = load_workbook(path, data_only=False, keep_links=False)
        try:
            if sheet_name not in workbook.sheetnames:
                raise KeyError(sheet_name)
            worksheet = workbook[sheet_name]
            max_row = int(worksheet.max_row or 0)
            max_column = int(worksheet.max_column or 0)
            for row in worksheet.iter_rows(min_row=row_start):
                for cell in row:
                    formula = _openpyxl_formula_text(cell)
                    if formula is None:
                        continue
                    if append_formula(
                        row=int(cell.row),
                        column=int(cell.column),
                        coordinate=cell.coordinate,
                        formula=formula,
                        array_range=(
                            str(getattr(cell.value, "ref", "") or "") or None
                        ),
                    ):
                        break
                if next_coordinate is not None:
                    break
        finally:
            workbook.close()
        reader = "openpyxl"

    return {
        "sheet": sheet_name,
        "sheet_role": role.role,
        "values_accessible": role.values_accessible,
        "max_row": max_row,
        "max_column": max_column,
        "formula_cells": formulas,
        "truncated": next_coordinate is not None,
        "next_start_row": next_coordinate[0] if next_coordinate else None,
        "next_start_column": next_coordinate[1] if next_coordinate else None,
        "reader": reader,
    }




def _public_runtime_text(value: Any, *, private_root: Any = "", limit: int) -> str:
    text = str(value or "")
    root = str(private_root or "")
    for token in {root, root.replace("\\", "/"), root.replace("/", "\\")}:
        if token:
            text = text.replace(token, "<candidate_workspace>")
    text = re.sub(r"(?i)(?<![A-Za-z0-9_])[A-Z]:[\\/][^\r\n]*", "<private_path>", text)
    return text[-max(0, int(limit)) :]


def _public_change(item: Any) -> dict[str, Any]:
    if not isinstance(item, dict):
        return {}
    return {
        key: (
            str(item.get(key) or "")[:120]
            if key in {"cell", "before", "after", "code"}
            else item.get(key)
        )
        for key in (
            "sheet",
            "cell",
            "before",
            "after",
            "value_changed",
            "style_changed",
            "change_kind",
            "change_origin",
            "formula_comparison",
            "changed_cell_count",
            "value_change_count",
            "style_change_count",
            "changed_cells",
            "value_changes",
            "style_changes",
            "style_only_changes",
            "formula_changes",
            "code",
        )
        if item.get(key) not in (None, "")
    }


def _public_calculation_fact(item: Any) -> dict[str, Any]:
    """Project one calculated-value fact without lossy diff coercion.

    ``_public_change`` is intentionally a compact diff projection and clips
    text fields.  Calculation facts are different: a formula and a value are
    evidence that may be compared or queried later, so zero, ``False``, empty
    strings, and long formulas must remain distinguishable.  The source item
    is copied only when a key is actually present; a missing cached value is
    therefore not turned into a fabricated ``null`` result.
    """

    if not isinstance(item, dict):
        return {}
    result: dict[str, Any] = {}
    for key in (
        "cell",
        "formula",
        "calculated_value",
        "calculation_status",
        "error_type",
        "data_type",
        "source",
    ):
        if key in item:
            result[key] = item[key]
    result["calculated_value_present"] = "calculated_value" in item
    if "calculated_value" not in item and "calculation_status" not in result:
        result["calculation_status"] = "unknown"
    return result


def _normalize_observation_fields(
    raw_fields: Any,
    *,
    default: tuple[str, ...] | None = None,
) -> tuple[list[str] | None, str | None]:
    """Compatibility wrapper around the shared observation contract."""

    return _normalize_observation_fields_shared(raw_fields, default=default)


def _project_cell_fact(fact: Any, fields: list[str]) -> dict[str, Any]:
    """Use the shared cell-fact projection for every model-facing reader."""

    return _project_cell_fact_shared(fact, fields)


def _exact_fact_value_equal(left: Any, right: Any) -> bool:
    """Compare a duplicated fact without Python's bool/int coercion.

    ``False == 0`` and ``1 == 1.0`` are true in Python, but those values have
    different workbook meanings and JSON representations.  The comparison is
    therefore type-sensitive and recursively exact for JSON-compatible
    values.  A serialization fallback also distinguishes ``-0.0`` from
    ``0.0`` and preserves high-precision numeric spellings.
    """

    if type(left) is not type(right):
        return False
    try:
        return json.dumps(
            left,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        ) == json.dumps(
            right,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        )
    except (TypeError, ValueError):
        return left == right


def _deduplicate_default_cell_fact(fact: Any, *, requested_fields=None) -> dict[str, Any]:
    """Remove only type-exact nested copies from one model-facing cell fact.

    The evidence-store/Python contract is deliberately untouched.  This
    helper never adds a per-cell explanation: an encoding note is added once
    at the containing payload only when the complete serialized payload is
    actually smaller.  If removing a duplicate would not save bytes, the
    caller keeps the original fact unchanged.
    """

    if not isinstance(fact, dict):
        return {}
    projected = dict(fact)
    storage = fact.get("storage")
    if isinstance(storage, dict):
        compact_storage = dict(storage)
        for top_level, nested in (
            ("value", "raw_value"),
            ("formula", "formula"),
            ("calculated_value", "calculated_value"),
            ("calculation_status", "calculation_status"),
        ):
            if (
                top_level in fact
                and nested in compact_storage
                and _exact_fact_value_equal(compact_storage[nested], fact[top_level])
            ):
                compact_storage.pop(nested, None)
        if compact_storage:
            projected["storage"] = compact_storage
        else:
            # Retain an explicit empty storage object: its presence is part of
            # the fact shape, while the marker explains why its duplicate
            # members are absent.
            projected["storage"] = {}
    display = fact.get("display")
    if isinstance(display, dict):
        compact_display = dict(display)
        if (
            "number_format" in fact
            and "number_format" in compact_display
            and _exact_fact_value_equal(
                compact_display["number_format"], fact["number_format"]
            )
        ):
            compact_display.pop("number_format", None)
        projected["display"] = compact_display
    if requested_fields and "value" in requested_fields and "value" in fact:
        # Explicit projection: internal Python storage labels are not an extra
        # requested field. Remove only labels proved by the public literal;
        # precision exceptions, typed dates, errors and unknown labels survive.
        value = fact["value"]
        kind = {str: "text", bool: "boolean", int: "number", float: "number",
                type(None): "blank"}.get(type(value))
        storage = projected.get("storage")
        if (kind and fact.get("content_kind") == kind and fact.get("data_type") != "f"
                and fact.get("value_available") is True and isinstance(storage, dict)):
            redundant = {"type": kind, "raw_value_type": type(value).__name__}
            compact_storage = {k: v for k, v in storage.items()
                               if k not in redundant or not _exact_fact_value_equal(v, redundant[k])}
            if compact_storage:
                projected["storage"] = compact_storage
            else:
                projected.pop("storage", None)
    return projected


_MODEL_FACT_ARRAY_KEYS = frozenset({"cells", "cell_facts"})
_MODEL_RESPONSE_CONTAINER_KEYS = frozenset({"observations", "results", "ranges"})
_MODEL_FACT_ENCODING = "lossless_deduplicated_v2"


def _public_json_size(value: Any) -> int:
    return len(
        json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")
    )


def _is_public_cell_fact(value: Any) -> bool:
    """Recognize the existing typed-cell contract, not arbitrary dictionaries."""

    return (
        isinstance(value, dict)
        and isinstance(value.get("cell"), str)
        and any(key in value for key in (
            "value", "formula", "calculated_value", "calculation_status",
            "storage", "display",
        ))
    )


def _deduplicate_model_response_facts(payload: Any) -> Any:
    """Compact only exact nested copies in known public cell-fact arrays.

    This runs on a JSON-safe copy at the final MCP response boundary. Python
    facts/read_facts and the internal evidence objects are not modified. The
    preview matrix, arbitrary user dictionaries/text, protocol, and transport
    thresholds remain untouched. If the full encoded response does not shrink
    after the one response-level marker, the original representation wins.
    """

    if not isinstance(payload, dict):
        return payload

    marker_seen = False
    marker_removed = 0
    facts_compacted = 0

    def visit_response(value: Any, *, compact_facts: bool = True, requested_fields=None) -> Any:
        nonlocal marker_seen, marker_removed, facts_compacted
        if isinstance(value, list):
            return [visit_response(item, compact_facts=compact_facts,
                                   requested_fields=requested_fields) for item in value]
        if isinstance(value, dict):
            requested_fields = value.get("observation_fields", requested_fields)
            updated: dict[str, Any] = {}
            for key, child in value.items():
                if (
                    key == "observation_encoding"
                    and child == _MODEL_FACT_ENCODING
                ):
                    if marker_seen:
                        marker_removed += 1
                        continue
                    marker_seen = True
                    updated[key] = child
                    continue

                if (
                    compact_facts
                    and key in _MODEL_FACT_ARRAY_KEYS
                    and isinstance(child, list)
                ):
                    compacted_items = []
                    for item in child:
                        if _is_public_cell_fact(item):
                            compact = _deduplicate_default_cell_fact(item, requested_fields=requested_fields)
                            if _public_json_size(compact) < _public_json_size(item):
                                compacted_items.append(compact)
                                facts_compacted += 1
                            else:
                                compacted_items.append(item)
                        else:
                            compacted_items.append(item)
                    updated[key] = compacted_items
                elif key in _MODEL_RESPONSE_CONTAINER_KEYS:
                    updated[key] = visit_response(child, compact_facts=compact_facts,
                                                  requested_fields=requested_fields)
                else:
                    updated[key] = child
            return updated
        return value

    original_size = _public_json_size(payload)
    base = visit_response(payload)
    if facts_compacted == 0:
        return base if marker_removed else payload

    if not marker_seen:
        base["observation_encoding"] = _MODEL_FACT_ENCODING
    if _public_json_size(base) < original_size:
        return base

    # Retain only the safe normalization of already duplicated encoding notes;
    # do not ship a cell-fact rewrite whose response-level net benefit is zero.
    if marker_removed:
        marker_seen = False
        marker_removed = 0
        facts_compacted = 0
        marker_only = visit_response(payload, compact_facts=False)
        return marker_only
    return payload


def _project_cell_observation_payload(
    payload: dict[str, Any],
    fields: list[str] | None,
) -> dict[str, Any]:
    """Project cells while retaining request/version/error metadata."""

    if fields is None:
        original_size = len(
            json.dumps(payload, ensure_ascii=False, allow_nan=False, default=str).encode(
                "utf-8"
            )
        )
        candidate = dict(payload)
        candidate["cells"] = [
            _deduplicate_default_cell_fact(item)
            for item in list(payload.get("cells") or [])
        ]
        candidate_size = len(
            json.dumps(candidate, ensure_ascii=False, allow_nan=False, default=str).encode(
                "utf-8"
            )
        )
        # A compact encoding is useful only when it is genuinely compact.  Do
        # not make small responses larger merely to advertise a transformation.
        if candidate_size < original_size:
            candidate["observation_encoding"] = "lossless_deduplicated_v2"
            marked_size = len(
                json.dumps(candidate, ensure_ascii=False, allow_nan=False, default=str).encode(
                    "utf-8"
                )
            )
            if marked_size <= original_size:
                return candidate
        return dict(payload)
    projected = dict(payload)
    projected["observation_fields"] = list(fields)
    projected["cells"] = [
        _project_cell_fact(item, fields)
        for item in list(payload.get("cells") or [])
    ]
    if "reference_facts" not in fields:
        for key in (
            "reference_facts",
            "reference_facts_truncated",
            "reference_fact_budget",
        ):
            projected.pop(key, None)
    return projected


def _project_range_preview(preview: dict[str, Any], fields: list[str] | None) -> dict[str, Any]:
    """Apply the canonical fact contract to an exact-range preview.

    The matrix is intentionally left in its legacy coordinate-oriented shape.
    ``cell_facts`` is a separate typed channel, however, so its formula value
    must mean the same thing as the cells/Python readers even when the caller
    omits an explicit field list.  Normalize a copy before projecting rather
    than mutating evidence-store data or reading the workbook a second time.
    """

    if fields is None:
        facts = preview.get("cell_facts")
        if isinstance(facts, list):
            preview["cell_facts"] = [
                _normalize_cell_fact_shared(item) for item in facts
            ]
            preview["cell_facts_semantics"] = "normalized_cell_facts_v1"
        return preview
    facts = preview.get("cell_facts")
    if isinstance(facts, list):
        preview["cell_facts"] = [_project_cell_fact(item, fields) for item in facts]
    else:
        preview["fields_unavailable"] = {
            "requested": list(fields),
            "reason": "cell facts were not returned for this range",
        }
    unsupported = [
        field for field in ("context", "dependencies", "reference_facts")
        if field in fields
    ]
    if unsupported:
        current = preview.get("fields_unavailable")
        if not isinstance(current, dict):
            current = {"requested": list(fields)}
            preview["fields_unavailable"] = current
        current["unsupported"] = unsupported
        current.setdefault(
            "use",
            'table_observe(requests=[...]) with kind=cells or dependencies for these facts',
        )
    preview["observation_fields"] = list(fields)
    if "style" not in fields:
        preview.pop("style_catalog", None)
    if isinstance(preview.get("window"), dict):
        preview["sheet_window_truncated"] = preview["window"].get("truncated")
    preview["requested_range_complete"] = preview.get("range_complete")
    return preview


def _project_sheet_preview(
    preview: dict[str, Any],
    fields: list[str] | None,
) -> dict[str, Any]:
    """Project an explicit sheet page without discarding its coordinate view.

    ``inspect_sheet`` has a useful legacy compact representation for callers
    that omit ``fields``.  An explicit projection is different: the caller is
    asking for cell facts, so the sparse facts must remain addressable and may
    not be replaced by ``cell_runs``.  Fields that a sheet-page reader cannot
    provide are labelled; the caller can then issue the dedicated cells,
    ranges, or dependency query instead of treating omission as an empty fact.
    """

    if fields is None:
        return _compact_workbook_preview_for_model(preview)
    requested = list(fields)
    facts = preview.get("cell_facts")
    if isinstance(facts, list):
        preview["cell_facts"] = [
            _project_cell_fact(item, requested)
            for item in facts
        ]
    else:
        preview["fields_unavailable"] = {
            "requested": requested,
            "reason": "cell facts were not returned for this sheet page",
        }
    unsupported = [
        field for field in ("context", "dependencies", "reference_facts")
        if field in requested
    ]
    if unsupported:
        current = preview.get("fields_unavailable")
        if not isinstance(current, dict):
            current = {"requested": requested}
            preview["fields_unavailable"] = current
        current["unsupported"] = unsupported
        current.setdefault(
            "use",
            'table_observe(requests=[...]) with kind=cells or dependencies for these facts',
        )
    preview["observation_fields"] = requested
    if isinstance(preview.get("window"), dict):
        preview["sheet_window_truncated"] = bool(
            preview["window"].get("truncated")
        )
    return preview


def _crop_sheet_preview_page(
    preview: dict[str, Any], *, max_rows: int = 8, max_columns: int = 12
) -> dict[str, Any]:
    """Derive the ordinary first page from an already-read complete small sheet.

    This is used only when the complete view exceeds its byte budget.  It
    avoids reopening/re-reading the workbook merely to fall back to the
    existing 8x12 page, and it preserves the remaining coordinates as an
    explicit continuation.
    """
    page = deepcopy(preview)
    old_window = dict(page.get("window") or {})
    old_rows = int(old_window.get("returned_row_count") or 0)
    old_columns = int(old_window.get("returned_column_count") or 0)
    rows = min(max(0, int(max_rows)), old_rows)
    columns = min(max(0, int(max_columns)), old_columns)
    row_start = int(old_window.get("returned_start_row") or 1)
    column_start = int(old_window.get("returned_start_column") or 1)
    page["preview"] = [list(row[:columns]) for row in list(page.get("preview") or [])[:rows]]
    page["coordinate_axes"] = {
        "rows": list(range(row_start, row_start + rows)),
        "columns": [get_column_letter(column_start + index) for index in range(columns)],
    }
    if isinstance(page.get("cell_facts"), list):
        last_row = row_start + rows - 1
        last_column = column_start + columns - 1
        kept = []
        for fact in page["cell_facts"]:
            if not isinstance(fact, dict):
                continue
            try:
                min_col, fact_row, max_col, _ = range_boundaries(str(fact.get("cell") or ""))
            except (TypeError, ValueError):
                continue
            fact_column = min_col
            if row_start <= fact_row <= last_row and column_start <= fact_column <= last_column:
                kept.append(fact)
        page["cell_facts"] = kept
        page["cell_facts_truncated"] = bool(page.get("cell_facts_truncated") or len(kept) < len(preview.get("cell_facts") or []))
        catalog = page.get("style_catalog")
        if isinstance(catalog, dict):
            used = {str(item.get("style_id")) for item in kept if item.get("style_id") is not None}
            page["style_catalog"] = {key: value for key, value in catalog.items() if key in used}
    returned_window = dict(old_window)
    returned_window.update(
        {
            "requested_rows": old_rows,
            "requested_columns": old_columns,
            "requested_end_row": row_start + old_rows - 1,
            "requested_end_column": column_start + old_columns - 1,
            "returned_row_count": rows,
            "returned_column_count": columns,
            "returned_cell_count": rows * columns,
            "returned_end_row": row_start + rows - 1 if rows else None,
            "returned_end_column": column_start + columns - 1 if columns else None,
            "request_clamped_by_safety_budget": rows < old_rows or columns < old_columns,
            "has_more_rows": rows < old_rows,
            "has_more_columns": columns < old_columns,
            "truncated": rows < old_rows or columns < old_columns,
            "next_start_row": (
                row_start + rows
                if rows < old_rows and not (columns < old_columns)
                else None
            ),
            "next_start_column": (
                column_start + columns
                if columns < old_columns and not (rows < old_rows)
                else None
            ),
            "safety_budget": {"max_rows": max_rows, "max_columns": max_columns, "max_cells": max_rows * max_columns},
        }
    )
    returned_window["remaining_rectangles"] = _unread_rectangle_bounds(
        start_row=row_start,
        start_column=column_start,
        end_row=row_start + old_rows - 1,
        end_column=column_start + old_columns - 1,
        returned_end_row=(row_start + rows - 1 if rows else None),
        returned_end_column=(column_start + columns - 1 if columns else None),
    )
    page["window"] = returned_window
    page["returned_range"] = _returned_a1_range(returned_window)
    page["continuation_ranges"] = _window_continuation_ranges(
        str(page.get("sheet") or ""), returned_window
    )
    return page


def _compact_observe_result(item: dict[str, Any], *, max_bytes: int) -> dict[str, Any]:
    """Bound one observation while retaining whole facts and a continuation.

    Receipt fitting is a transport concern, not a reason to clip formulas or
    values.  When a range/object response is too large, complete fact records
    are omitted as units and the response explains how to query the candidate
    again.  This keeps the status of the underlying read separate from the
    fact that the *receipt* was compacted.
    """

    entry = {
        key: item[key]
        for key in (
            "request_index",
            "request_source",
            "kind",
            "artifact_name",
            "status",
            "sheet",
            "object_kind",
            "reason",
            "failure_code",
            "origin",
            "model_actionable",
            "allowed_fields",
            "observation_fields",
            "candidate_id",
            "before_status",
        )
        if key in item
    }
    for key in (
        "requested_range_count",
        "returned_range_count",
        "truncated",
        "next_offset",
        "continuation",
    ):
        if key in item:
            entry[key] = item[key]

    # ``read_complete`` describes the underlying candidate-bound read.  It is
    # deliberately separate from ``receipt_complete`` below: a complete read
    # may still be compacted by the transport budget, and a partial read must
    # never be presented as complete merely because its header fits.
    status = str(item.get("status") or "")
    entry["coordinate_read_complete"] = bool(
        item.get(
            "coordinate_read_complete",
            item.get("read_complete", status in {"complete", "observed"}),
        )
    ) and status not in {"unavailable", "invalid_request"}
    entry["fields_complete"] = bool(
        item.get("fields_complete", item.get("read_complete", status in {"complete", "observed"}))
    ) and status not in {"unavailable", "invalid_request"}
    entry["read_complete"] = (
        entry["coordinate_read_complete"] and entry["fields_complete"]
    ) and status not in {"partial", "unavailable", "invalid_request"}
    entry["receipt_complete"] = True

    def fits(value: dict[str, Any]) -> bool:
        return len(json.dumps(value, ensure_ascii=False, default=str).encode("utf-8")) <= max_bytes

    continuation_request = item.get("_continuation_request")
    if not isinstance(continuation_request, dict):
        continuation_request = None

    cells = item.get("cells")
    if isinstance(cells, list):
        entry["cells"] = list(cells)
    watched_cells = item.get("watched_cells")
    if isinstance(watched_cells, list):
        entry["watched_cells"] = list(watched_cells)

    ranges = item.get("ranges")
    if isinstance(ranges, list):
        entry["ranges"] = list(ranges)
    objects = item.get("objects")
    if isinstance(objects, list):
        entry["objects"] = list(objects)
    if isinstance(item.get("results"), list):
        # Unified readers already retain their own exact paging and status.
        # Do not erase new query kinds through the old cells/ranges whitelist.
        entry["results"] = item["results"]
        # These payloads retain individual request completeness/continuations;
        # the aggregate booleans above still distinguish coordinates from
        # requested fields and are not removed merely because results are
        # nested.
    if not entry.get("read_complete") and continuation_request is not None:
        # A partial/unavailable read needs a continuation even when its header
        # and first page fit the receipt.  It points only to the missing facts
        # for this exact candidate/version; a transport truncation is separate.
        entry["continuation"] = continuation_request
    if fits(entry):
        return entry

    # Matrix previews are useful in the normal range tool, but a large
    # execute-time receipt should carry exact metadata and a small number of
    # complete fact records instead of an oversized duplicated matrix.
    if isinstance(ranges, list):
        compact_ranges: list[dict[str, Any]] = []
        for raw_range in ranges[:8]:
            if not isinstance(raw_range, dict):
                continue
            compact_range = {
                key: raw_range[key]
                for key in (
                    "sheet",
                    "requested_range",
                    "returned_range",
                    "range_complete",
                    "window",
                    "observation_fields",
                    "fields_unavailable",
                )
                if key in raw_range
            }
            facts = raw_range.get("cell_facts")
            if isinstance(facts, list):
                compact_range["cell_facts"] = list(facts[:8])
                if len(facts) > 8:
                    compact_range["cell_facts_omitted"] = len(facts) - 8
            compact_range["omitted_fields"] = ["preview"]
            compact_range["continuation"] = continuation_request or {
                "tool": "inspect_ranges",
                "arguments": {
                    "candidate_id": item.get("candidate_id"),
                    "artifact_name": item.get("artifact_name"),
                    "ranges": [
                        {
                            "sheet": raw_range.get("sheet") or item.get("sheet"),
                            "range": (
                                raw_range.get("requested_range")
                                or raw_range.get("returned_range")
                            ),
                            "fields": item.get("observation_fields") or [],
                        }
                    ],
                },
            }
            compact_ranges.append(compact_range)
        entry["ranges"] = compact_ranges
        entry["receipt_observation_truncated"] = True
        entry["receipt_complete"] = False
    if isinstance(objects, list):
        entry["objects"] = list(objects[:4])
        if len(objects) > 4:
            entry["objects_omitted"] = len(objects) - 4
        entry["receipt_observation_truncated"] = True
        entry["receipt_complete"] = False
        entry["continuation"] = continuation_request or {
            "tool": "inspect_workbook_objects",
            "arguments": {
                "candidate_id": item.get("candidate_id"),
                "artifact_name": item.get("artifact_name"),
                "kind": item.get("object_kind"),
                "sheet": item.get("sheet"),
            },
        }
    if isinstance(cells, list) and not fits(entry):
        entry["cells"] = list(cells[:8])
        if len(cells) > 8:
            entry["cells_omitted"] = len(cells) - 8
        entry["receipt_observation_truncated"] = True
        entry["receipt_complete"] = False
        entry["continuation"] = continuation_request or {
            "tool": "inspect_workbook_cells",
            "arguments": {
                "candidate_id": item.get("candidate_id"),
                "artifact_name": item.get("artifact_name"),
                "cells": [
                    {
                        "sheet": fact.get("sheet") or item.get("sheet"),
                        "cell": fact.get("cell"),
                    }
                    for fact in cells[:8]
                    if isinstance(fact, dict) and fact.get("cell")
                ],
                "fields": item.get("observation_fields") or [],
            },
        }
    if isinstance(watched_cells, list) and not fits(entry):
        entry["watched_cells"] = list(watched_cells[:4])
        if len(watched_cells) > 4:
            entry["watched_cells_omitted"] = len(watched_cells) - 4
        entry["receipt_observation_truncated"] = True
        entry["receipt_complete"] = False
    if not fits(entry):
        # The status, identity, and reason are the minimum truthful response;
        # no individual formula/value is sliced into a misleading fragment.
        keep = {
            key: entry[key]
            for key in (
                "request_index",
                "request_source",
                "kind",
                "artifact_name",
                "status",
                "sheet",
                "object_kind",
                "reason",
                "failure_code",
                "origin",
                "model_actionable",
                "candidate_id",
                "coordinate_read_complete",
                "fields_complete",
            )
            if key in entry
        }
        keep["receipt_observation_truncated"] = True
        keep["receipt_complete"] = False
        keep["coordinate_read_complete"] = bool(
            entry.get("coordinate_read_complete")
        )
        keep["fields_complete"] = bool(entry.get("fields_complete"))
        keep["read_complete"] = bool(entry.get("read_complete"))
        keep["continuation"] = continuation_request or {
            "tool": "candidate-bound observation",
            "arguments": {"candidate_id": item.get("candidate_id")},
        }
        entry = keep
    return entry


def _compact_observe_results(
    items: Any,
    *,
    max_items: int = 8,
    max_bytes: int = 6800,
) -> list[dict[str, Any]]:
    """Pack observations without allowing one request to starve the others.

    The historical packer tried to fit the first large range, then popped the
    newest entries when the shared byte budget was still exceeded.  That made
    a later, small but decisive range invisible on the first page.  R2 keeps
    the old public receipt shape but uses the fair-page planner as the
    admission check: every request receives a compact entry, while details
    remain behind its existing continuation.  No business answer is inferred
    and no cell fact is silently discarded.
    """

    raw_items = [
        item for item in list(items or [])[:max(0, int(max_items))]
        if isinstance(item, dict)
    ]
    if not raw_items:
        return []
    budget = max(256, int(max_bytes))
    complete = [
        _compact_observe_result(
            raw,
            max_bytes=len(json.dumps(raw, ensure_ascii=False, default=str).encode("utf-8")) + 1024,
        )
        for raw in raw_items
    ]
    if len(json.dumps(complete, ensure_ascii=False, default=str).encode("utf-8")) <= budget:
        return complete
    return _r2_fair_compact_observations(raw_items, budget)


def _r2_fair_compact_observations(
    raw_items: list[dict[str, Any]], budget: int
) -> list[dict[str, Any]]:
    """Build a bounded, request-complete receipt for the R2 runtime path.

    ``plan_fair_first_page`` is intentionally only a transport planner.  The
    existing observation receipt remains the public ABI, so we use the plan to
    establish identity/order and then render the familiar compact records.
    If even the compact envelopes exceed the configured budget, all envelopes
    are still returned with their existing continuation/truncation facts; the
    runtime never drops a requested range merely because an earlier range is
    large.
    """

    if not raw_items:
        return []
    descriptors: list[dict[str, Any]] = []
    by_id: dict[str, dict[str, Any]] = {}
    for index, raw in enumerate(raw_items):
        identity = raw.get("request_id")
        if identity in (None, ""):
            identity = raw.get("request_index", index)
        request_id = str(identity)
        if request_id in by_id:
            request_id = f"{request_id}#{index}"
        by_id[request_id] = raw
        descriptors.append(
            {
                "request_id": request_id,
                "sheet": raw.get("sheet") or raw.get("sheet_name"),
                "range": raw.get("range") or raw.get("requested_range"),
                "label": raw.get("request_source") or raw.get("kind"),
                "compact": _compact_observe_result(
                    raw, max_bytes=max(256, budget // max(1, len(raw_items)))
                ),
                "detail": raw.get("detail"),
                "continuation": raw.get("continuation")
                or raw.get("continuation_request")
                or raw.get("_continuation"),
            }
        )

    try:
        plan = plan_fair_first_page(descriptors, max_chars=max(256, budget))
        ordered_ids = [item["request_id"] for item in plan.first_page["items"]]
    except (FairPageBudgetError, ValueError, TypeError):
        # A malformed optional descriptor must not turn a valid observation
        # into a missing one.  Preserve the runtime's request order and use
        # the existing compact receipt as the conservative fallback.
        ordered_ids = list(by_id)

    per_item = max(256, budget // max(1, len(ordered_ids)))
    compact = [
        _compact_observe_result(by_id[request_id], max_bytes=per_item)
        for request_id in ordered_ids
        if request_id in by_id
    ]
    if len(json.dumps(compact, ensure_ascii=False, default=str).encode("utf-8")) <= budget:
        return compact

    # Keep every request represented even under a pathological budget.  The
    # existing compact helper carries the exact continuation when details are
    # omitted; mark the record incomplete rather than hiding it.
    envelopes: list[dict[str, Any]] = []
    for request_id in ordered_ids:
        entry = _compact_observe_result(by_id[request_id], max_bytes=256)
        entry["receipt_complete"] = False
        envelopes.append(entry)
    return envelopes


def _strip_observation_private_fields(value: Any) -> Any:
    """Remove internal continuation metadata before a receipt reaches the model."""

    if isinstance(value, dict):
        return {
            key: _strip_observation_private_fields(item)
            for key, item in value.items()
            if not str(key).startswith("_")
        }
    if isinstance(value, list):
        return [_strip_observation_private_fields(item) for item in value]
    return value


def _normalize_observe_requests(
    raw_requests: Any,
) -> tuple[list[dict[str, Any]] | None, str | None]:
    """Validate the optional execute-time observation envelope.

    Invalid *items* are retained as per-item results so a malformed optional
    query never discards an otherwise valid candidate.  A malformed top-level
    container cannot be associated with a candidate and is rejected before
    execution.
    """

    # Keep one protocol implementation for live and saved backends.  The
    # shared validator is deliberately the only implementation so the MCP
    # saved-artifact path and the live Excel path cannot drift.
    return _normalize_observe_requests_shared(
        raw_requests,
        max_requests=_MAX_EXECUTE_OBSERVE_REQUESTS,
        max_cells=_MAX_EXECUTE_OBSERVE_CELLS,
    )


class ReaderResponseProtocolError(ValueError):
    """A reader returned a response that is not a valid public envelope."""


def _reader_response_text(response: dict[str, Any]) -> str:
    """Extract a bounded text diagnostic without assuming it is JSON."""

    content = response.get("content")
    if not isinstance(content, list) or not content:
        return ""
    first = content[0]
    if not isinstance(first, dict) or first.get("type") != "text":
        return ""
    text = first.get("text")
    return text if isinstance(text, str) else ""


def _decode_reader_response(response: Any) -> tuple[str, Any]:
    """Decode one local reader response while preserving structured errors.

    Reader handlers are MCP-style functions.  Their error path intentionally
    has both a human-readable ``ERROR: ...`` text block and an exact
    ``structuredContent.error`` object.  Treating the text block as JSON loses
    the error code and turns a useful parameter/Excel error into a misleading
    ``JSONDecodeError``.  This helper is the only boundary decoder used by the
    unified query fan-out.

    Returns ``("ok", payload)`` for a valid normal response and
    ``("error", payload)`` for a structured reader error.  A normal response
    with non-JSON content raises ``ReaderResponseProtocolError`` because it is
    a tool/transport defect, not a model request defect.
    """

    if not isinstance(response, dict):
        raise ReaderResponseProtocolError("reader response must be an object")
    structured = response.get("structuredContent")
    structured_error = (
        isinstance(structured, dict)
        and isinstance(structured.get("error"), dict)
    )
    if response.get("isError") is True or structured_error:
        if isinstance(structured, dict) and structured_error:
            return "error", structured
        text = _reader_response_text(response)
        return "error", {
            "schema_version": "tableflow.processing.error.v1",
            "error": {
                "code": "reader_error",
                "message": text or "reader returned an error",
                "details": {},
            },
        }
    if structured is not None:
        if not isinstance(structured, dict):
            raise ReaderResponseProtocolError(
                "reader structuredContent must be an object"
            )
        return "ok", structured
    text = _reader_response_text(response)
    if not text:
        raise ReaderResponseProtocolError(
            "reader response has no text or structuredContent payload"
        )
    # Older local readers sometimes emitted the historical ``ERROR: ...``
    # text without setting ``isError``.  It is still an error envelope, not a
    # JSON document; preserve that diagnostic rather than exposing a parser
    # exception.  Other non-JSON normal text remains a protocol fault below.
    if text.lstrip().casefold().startswith("error:"):
        return "error", {
            "schema_version": "tableflow.processing.error.v1",
            "error": {
                "code": "reader_error",
                "message": text,
                "details": {},
            },
        }
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ReaderResponseProtocolError(
            "reader returned non-JSON content"
        ) from exc
    if not isinstance(payload, (dict, list)):
        raise ReaderResponseProtocolError(
            "reader JSON payload must be an object or array"
        )
    return "ok", payload


_PROPERTY_TRUNCATION_KEYS = frozenset(
    {
        "series_truncated",
        "rules_truncated",
        "filter_columns_truncated",
        "merged_ranges_truncated",
        "row_fields_truncated",
        "column_fields_truncated",
        "page_fields_truncated",
        "data_fields_truncated",
        "trendlines_truncated",
        "point_overrides_truncated",
        "values_truncated",
        "custom_filters_truncated",
        "objects_omitted_by_bytes",
        "object_detail_omitted",
        "response_truncated",
    }
)


def _payload_has_field_failure_marker(payload: Any) -> bool:
    """Return whether a known field/detail marker explains incompleteness.

    ``status='partial'`` and ``read_complete=false`` are deliberately
    overloaded in older readers.  Only an explicit field/detail marker lets
    us keep the coordinate part of a read complete; otherwise the coordinate
    completeness must be conservative.  The traversal is limited to known
    observation containers so a cell value named ``status`` or ``error`` is
    never treated as protocol metadata.
    """

    if not isinstance(payload, dict):
        return False
    if any(
        key in payload and bool(payload.get(key))
        for key in ("fields_unavailable", "unsupported_fields")
    ):
        return True
    if any(
        key in payload and payload.get(key) is True
        for key in _PROPERTY_TRUNCATION_KEYS
    ):
        return True
    field_status = payload.get("field_status")
    if isinstance(field_status, dict):
        failed_states = {
            "unsupported", "unavailable", "missing", "error", "failed",
            "partial", "not_supported",
        }
        if any(
            str(value).casefold() in failed_states
            for value in field_status.values()
        ):
            return True
    for key in ("ranges", "results", "objects", "cells", "cell_facts"):
        nested = payload.get(key)
        if isinstance(nested, list) and any(
            _payload_has_field_failure_marker(item)
            for item in nested
            if isinstance(item, dict)
        ):
            return True
    return False


def _payload_coordinate_complete(payload: Any) -> bool:
    """Return whether the requested coordinates/pages were delivered.

    This intentionally ignores ``fields_unavailable``.  A range can be read
    completely while an optional relationship field is unavailable; callers
    need that distinction instead of one overloaded boolean.
    """

    if not isinstance(payload, dict):
        # A normal list response has no reader metadata to contradict
        # completeness; the decoder still guarantees it is a valid payload.
        return True
    if isinstance(payload.get("error"), dict):
        return False
    # Tool-message pagination is not a coordinate-read failure. The workbook
    # reader may have completed a query even when its saved message still has
    # transport pages to deliver.
    if payload.get("range_complete") is False:
        return False
    if payload.get("truncated") is True or payload.get("sheet_window_truncated") is True:
        return False
    window = payload.get("window")
    if (
        isinstance(window, dict)
        and window.get("scope") == "requested_range"
        and window.get("truncated") is True
    ):
        return False
    if payload.get("version_status") == "version_changed":
        return False
    status = str(payload.get("status") or "").casefold()
    if status in {"truncated", "unavailable", "invalid_request", "error"}:
        return False
    # A partial/object response can be coordinate-complete when the only
    # missing material is an explicitly marked optional property.  Without
    # that marker, ``partial`` is not enough evidence to claim coordinates
    # were fully read.  The same rule handles legacy read_complete=false.
    if status == "partial" and not _payload_has_field_failure_marker(payload):
        return False
    if payload.get("read_complete") is False and not _payload_has_field_failure_marker(payload):
        return False
    # Only inspect known *payload* containers.  Cell facts and object records
    # are business dictionaries and may legitimately contain a ``status`` or
    # ``error`` value; do not recurse through those as if they were envelopes.
    ranges = payload.get("ranges")
    if isinstance(ranges, list):
        for item in ranges:
            if not isinstance(item, dict):
                continue
            if item.get("range_complete") is False or item.get("truncated") is True:
                return False
            item_window = item.get("window")
            if (
                isinstance(item_window, dict)
                and item_window.get("scope") == "requested_range"
                and item_window.get("truncated") is True
            ):
                return False
    results = payload.get("results")
    if isinstance(results, list) and any(
        not _payload_coordinate_complete(item)
        for item in results
        if isinstance(item, dict)
    ):
        return False
    return True


def _payload_fields_complete(payload: Any) -> bool:
    """Return whether all explicitly requested fact groups were delivered.

    Only field-specific markers are considered.  This avoids walking every
    business dictionary and mistaking a cell value named ``status`` or
    ``error`` for an observation failure.
    """

    if not isinstance(payload, dict):
        return True
    unavailable = payload.get("fields_unavailable")
    if isinstance(unavailable, (list, tuple, set, dict, str)) and bool(unavailable):
        return False
    unsupported = payload.get("unsupported_fields")
    if isinstance(unsupported, (list, tuple, set, dict, str)) and bool(unsupported):
        return False
    field_status = payload.get("field_status")
    if isinstance(field_status, dict):
        failed_states = {
            "unsupported", "unavailable", "missing", "error", "failed",
            "partial", "not_supported",
        }
        if any(str(value).casefold() in failed_states for value in field_status.values()):
            return False
    # Object and range readers paginate long property lists independently of
    # the outer object list.  A returned object identity is still usable, but
    # the requested detail is not complete while one of these explicit
    # markers is true.  Never infer this from arbitrary business keys.
    if any(
        payload.get(key) is True
        for key in _PROPERTY_TRUNCATION_KEYS
    ):
        return False
    if payload.get("truncated") is True:
        return False
    # Field markers can occur at the payload, range, cell, or object level;
    # those are all explicit field-specific keys, so unlike generic status
    # values it is safe to inspect them recursively.
    for key in ("ranges", "results", "objects", "cells", "cell_facts"):
        nested = payload.get(key)
        if isinstance(nested, list) and any(
            not _payload_fields_complete(item) for item in nested
            if isinstance(item, dict)
        ):
            return False
    return True


def _payload_read_complete(payload: Any) -> bool:
    """Return whether coordinates *and requested fields* are complete.

    ``status='returned'`` only describes dispatch.  The separate helpers are
    exported for the inspection aggregator so ``coordinate_read_complete``
    can remain true when only an optional field is unavailable.
    """

    if isinstance(payload, dict) and payload.get("read_complete") is False:
        # A reader may explicitly mark an otherwise well-formed payload as
        # incomplete for a reason not represented by a range/truncation flag.
        # Keep the aggregate conservative; the coordinate helper remains
        # available when callers need to separate that case.
        return False
    return _payload_coordinate_complete(payload) and _payload_fields_complete(payload)


def _request_error_details(exc: Exception) -> dict[str, Any]:
    """Build bounded, actionable details for a rejected query envelope.

    Query validation errors originate in the shared registry/normalizer and
    are intentionally plain ``ValueError`` instances for compatibility.  We
    enrich only the stable facts that can be determined from their message;
    the full request and private paths never enter the model receipt.
    """

    message = str(exc)
    details: dict[str, Any] = {
        "exception_type": type(exc).__name__,
        "execution_repeated": False,
    }
    if "unknown " in message and " request field" in message:
        details["parameter"] = "request"
        details["received_shape"] = "object with unsupported field(s)"
    elif "missing required field" in message:
        details["parameter"] = "request"
        details["received_shape"] = "object missing required field(s)"
    elif "conflicts" in message:
        details["parameter"] = "target"
        details["received_shape"] = "conflicting target selectors"
    elif "kind must" in message:
        details["parameter"] = "kind"
        details["received_shape"] = "non-registered query kind"
    return details


def _native_method_signature(node: Any, ast_module: Any) -> str:
    """Render a Workbook facade signature without exposing the ``self`` slot."""

    args = node.args
    positional = list(getattr(args, "posonlyargs", ())) + list(args.args)
    if positional and positional[0].arg == "self":
        positional = positional[1:]
    defaults = [None] * (len(positional) - len(args.defaults)) + list(args.defaults)
    parts: list[str] = []
    for argument, default in zip(positional, defaults):
        rendered = argument.arg
        if default is not None:
            rendered += "=" + ast_module.unparse(default)
        parts.append(rendered)
    if args.vararg is not None:
        parts.append("*" + args.vararg.arg)
    elif args.kwonlyargs:
        parts.append("*")
    for argument, default in zip(args.kwonlyargs, args.kw_defaults):
        rendered = argument.arg
        if default is not None:
            rendered += "=" + ast_module.unparse(default)
        parts.append(rendered)
    if args.kwarg is not None:
        parts.append("**" + args.kwarg.arg)
    return f"{node.name}({', '.join(parts)})"


def _public_workbook_state(value: Any, *, max_objects: int = 12) -> dict[str, Any] | None:
    """Project saved-workbook observations without private paths or identities.

    Operation receipts describe calls made during execution.  This projection
    is deliberately a separate, bounded state envelope so a model cannot
    mistake an operation parameter for proof that the saved workbook contains
    that object.  Detailed fields remain available through
    ``inspect_workbook_objects``.
    """

    if not isinstance(value, dict):
        return None
    result: dict[str, Any] = {
        key: value[key]
        for key in (
            "schema_version",
            "status",
            "source",
            "version_bound_to",
            "kind",
            "total_count",
            "truncated",
            "next_offset",
            "message",
        )
        if key in value and value[key] not in (None, "")
    }
    objects: list[dict[str, Any]] = []
    for item in list(value.get("objects") or [])[:max(0, int(max_objects))]:
        if not isinstance(item, dict):
            continue
        # Saved facts, not operation arguments. Omit whole detail fields
        # rather than shortening formulas or references into false facts.
        clean = {
            key: item[key]
            for key in ("kind", "id", "name", "sheet", "location")
            if key in item and item[key] not in (None, "")
        }
        detail_fields = (
            "ref", "header_row_count", "totals_row_shown", "filter_columns",
            "chart_type", "series_count", "series", "rules", "source",
            "row_fields", "column_fields", "page_fields", "data_fields",
            "refresh_on_load", "inspection_status", "calculation_status", "limitation",
            "validation_type", "operator", "formula1", "formula2", "allow_blank",
        )
        omitted = []
        for key in detail_fields:
            if key not in item:
                continue
            fragment = {key: item[key]}
            fragment.update({k: v for k, v in item.items() if k.startswith(key + "_")})
            prospective = {**result, "objects": [*objects, {**clean, **fragment}]}
            if len(json.dumps(prospective, ensure_ascii=False).encode("utf-8")) <= 3500:
                clean.update(fragment)
            else:
                omitted.append(key)
        if omitted:
            clean["omitted_fields"] = omitted
        if clean:
            objects.append(clean)
    result["objects"] = objects
    if len(list(value.get("objects") or [])) > len(objects):
        result["objects_truncated"] = True
        # State receipts always start at object offset zero.
        result["next_offset"] = len(objects)
    result["details_tool"] = "inspect_workbook_objects"
    return result


def _coalesced_changed_ranges(items: Any) -> list[dict[str, Any]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for item in items or []:
        if not isinstance(item, dict):
            continue
        qualified = str(item.get("cell") or "")
        if "!" not in qualified:
            continue
        sheet, coordinate = qualified.rsplit("!", 1)
        grouped.setdefault(sheet, []).append(
            {
                "cell": coordinate,
                "style_id": 1,
                "content_kind": (
                    "value_and_style"
                    if item.get("value_changed") and item.get("style_changed")
                    else "value"
                    if item.get("value_changed")
                    else "style"
                ),
            }
        )
    ranges: list[dict[str, Any]] = []
    for sheet, facts in sorted(grouped.items(), key=lambda item: item[0].casefold()):
        for run in _coalesced_style_runs(facts):
            ranges.append(
                {
                    "sheet": sheet,
                    "range": run["range"],
                    "change_kind": run["content_kind"],
                }
            )
    return ranges


def _compact_watched_evidence(
    watched: dict[str, Any],
    *,
    max_cells: int,
) -> dict[str, Any]:
    raw_cells = [
        item for item in watched.get("watched_cells") or [] if isinstance(item, dict)
    ]
    cells = []
    for item in raw_cells[:max_cells]:
        cells.append(
            {
                "cell": item.get("cell"),
                "changed_fields": list(item.get("changed_fields") or [])[:4],
                "before": item.get("before"),
                "after": item.get("after"),
                "after_direct_precedents": list(
                    item.get("after_direct_precedents") or []
                )[:8],
                "after_direct_dependents": list(
                    item.get("after_direct_dependents") or []
                )[:8],
                "unresolved_formula_references": list(
                    item.get("unresolved_formula_references") or []
                )[:6],
            }
        )
    return {
        "status": watched.get("status"),
        "artifact_name": watched.get("artifact_name"),
        "watched_cells": cells,
        "watched_cells_truncated": bool(
            watched.get("watched_cells_truncated") or len(raw_cells) > max_cells
        ),
        "calculation_propagation": watched.get("calculation_propagation"),
        "authority": watched.get("authority"),
        **({"reason": watched.get("reason")} if watched.get("reason") else {}),
    }


def _ordered_candidate_receipt(receipt: dict[str, Any]) -> dict[str, Any]:
    """Requested facts first, except execution/delivery failure diagnostics.

    Check transitions/coverage are supporting context at the end. No verdict,
    fact, optional observation, or completion action is created by ordering.
    """
    fatal = (receipt.get("execution") or {}).get("ok") is False or receipt.get("accepted") is False
    fatal = fatal or (receipt.get("accepted") is True and receipt.get("artifacts") == [])
    fatal = fatal or any(item.get("readable") is False for item in receipt.get("artifacts", []) if isinstance(item, dict))
    front = ["candidate_id"]
    errors = ["execution", "factual_blockers", "infrastructure_issues"] if fatal else ["factual_blockers", "infrastructure_issues", "execution"]
    if fatal:
        front += errors + ["observations", "contract_observations"]
    else:
        front += ["observations"] + errors + ["contract_observations"]
    front += ["declared_contract_delta", "artifacts", "watched_workbook_evidence"]
    tail = ["check_transition", "receipt_truncated", "receipt_policy"]
    result = {key: receipt[key] for key in front if key in receipt}
    result.update({key: value for key, value in receipt.items() if key not in front + tail})
    result.update({key: receipt[key] for key in tail if key in receipt})
    if isinstance(result.get("artifacts"), list):
        result["artifacts"] = [
            {**{key: item[key] for key in ("name", "workbook_diff") if key in item},
             **{key: value for key, value in item.items() if key not in ("name", "workbook_diff")}}
            if isinstance(item, dict) else item
            for item in result["artifacts"]
        ]
    return result


def _fit_candidate_receipt(
    receipt: dict[str, Any], *, max_bytes: int = 12000, _allow_opt_in_raise: bool = True,
) -> dict[str, Any]:
    # Requested facts use lossless paging, never the summary's allowance.
    summary = deepcopy(receipt)
    observations = summary.pop("observations", None)
    # The diff is already bounded when collected. Do not turn its concrete
    # before/after pairs back into mere counts to make room for summaries.
    # Keep artifact association by position (names need not be unique).
    diffs = {}
    for index, artifact in enumerate(summary.get("artifacts") or []):
        if isinstance(artifact, dict) and isinstance(artifact.get("workbook_diff"), dict):
            diffs[index] = artifact.pop("workbook_diff")
    fitted = _fit_candidate_receipt_content(
        summary, max_bytes=max_bytes, _allow_opt_in_raise=_allow_opt_in_raise,
    )
    if diffs:
        artifacts = fitted.setdefault("artifacts", [])
        for index, diff in diffs.items():
            while len(artifacts) <= index:
                original = receipt['artifacts'][len(artifacts)]
                artifacts.append({key: original[key] for key in ('name', 'kind', 'readable') if key in original})
            artifacts[index]['workbook_diff'] = diff
    # Process exit success does not mean its saved workbook is readable.
    # Preserve the already-sanitized, bounded artifact error after summary
    # fitting too; otherwise the model sees only "unreadable" without a cause.
    for index, artifact in enumerate(receipt.get("artifacts") or []):
        if isinstance(artifact, dict) and artifact.get("error"):
            artifacts = fitted.setdefault("artifacts", [])
            while len(artifacts) <= index:
                original = receipt['artifacts'][len(artifacts)]
                artifacts.append({key: original[key] for key in ('name', 'kind', 'readable') if key in original})
            artifacts[index]['error'] = artifact['error']
    if isinstance(observations, list):
        size = len(json.dumps(observations, ensure_ascii=False, default=str).encode("utf-8"))
        fitted["observations"] = _compact_observe_results(
            observations, max_items=len(observations), max_bytes=size + 4096,
        )
    # Summary fitting must not remove the execution failure or its reason.
    if (receipt.get("execution") or {}).get("ok") is False:
        for key in ("execution", "factual_blockers", "infrastructure_issues"):
            if key in receipt:
                fitted[key] = receipt[key]
    return _ordered_candidate_receipt(fitted)


def _fit_candidate_receipt_content(
    receipt: dict[str, Any],
    *,
    max_bytes: int = 3600,
    _allow_opt_in_raise: bool = True,
) -> dict[str, Any]:
    # Only supporting summaries are fitted here; explicit requests are
    # attached losslessly by the caller and paged at the MCP boundary.
    if _allow_opt_in_raise and receipt.get("watched_workbook_evidence") is not None:
        max_bytes = max(max_bytes, 12000)
    if len(json.dumps(receipt, ensure_ascii=False, default=str).encode("utf-8")) <= max_bytes:
        return receipt
    receipt["receipt_truncated"] = True
    for artifact in receipt.get("artifacts") or []:
        if not isinstance(artifact, dict):
            continue
        diff = artifact.get("workbook_diff") or {}
        changes = list(diff.get("changed_cells") or [])
        diff["changed_cells"] = changes[:2]
        diff["changed_cells_truncated"] = bool(diff.get("changed_cells_truncated") or len(changes) > 2)
        ranges = list(diff.get("changed_ranges") or [])
        diff["changed_ranges"] = ranges[:12]
        if len(ranges) > 12:
            diff["changed_ranges_complete"] = False
        # Recalculated values are requested evidence, not decorative detail.
        # Trim operation and diff context first; never erase the only values
        # that let the model observe what Excel actually returned.  The public
        # artifact already contains projected operation events/state, so do
        # not retain a dead nested ``workbook_operations`` trim path here.
    execution = receipt.get("execution") or {}
    execution["stdout_tail"] = str(execution.get("stdout_tail") or "")[-160:]
    execution["stderr_tail"] = str(execution.get("stderr_tail") or "")[-500:]
    if len(json.dumps(receipt, ensure_ascii=False, default=str).encode("utf-8")) > max_bytes:
        for artifact in receipt.get("artifacts") or []:
            if isinstance(artifact, dict):
                diff = artifact.get("workbook_diff") or {}
                if diff.pop("changed_cells", None):
                    diff["changed_cells_truncated"] = True
    if len(json.dumps(receipt, ensure_ascii=False, default=str).encode("utf-8")) <= max_bytes:
        return receipt
    minimal = {
        "observation_schema_version": _OBSERVATION_SCHEMA_VERSION,
        "accepted": bool(receipt.get("accepted")),
        "candidate_id": receipt.get("candidate_id"),
        "base_candidate_id": receipt.get("base_candidate_id"),
        "evidence_status": receipt.get("evidence_status"),
        "execution": {
            "ok": (receipt.get("execution") or {}).get("ok"),
            "returncode": (receipt.get("execution") or {}).get("returncode"),
            "stderr_tail": str(
                (receipt.get("execution") or {}).get("stderr_tail") or ""
            )[-300:],
        },
        "artifacts": [
            {
                "name": item.get("name"),
                "kind": item.get("kind"),
                "readable": item.get("readable"),
                "size_bytes": item.get("size_bytes"),
                "workbook_diff": {
                    key: (item.get("workbook_diff") or {}).get(key)
                    for key in (
                        "changed_cell_count",
                        "value_change_count",
                        "style_change_count",
                    )
                },
                "excel_recalculation": {
                    "status": (item.get("excel_recalculation") or {}).get("status"),
                    "reason": str((item.get("excel_recalculation") or {}).get("reason") or "")[:200],
                    "calculated_values": [
                        _public_calculation_fact(value)
                        for value in list(
                            (item.get("excel_recalculation") or {}).get("calculated_values")
                            or []
                        )[:4]
                    ],
                    **({
                        "calculated_values_truncated": True,
                        "calculated_values_continuation": (
                            "Read calculated values with table_native: source is the saved workbook path; operations contains method=read with sheet/address arguments and read_state=saved."
                        ),
                    } if (
                        (item.get("excel_recalculation") or {}).get("calculated_values_truncated")
                        or len(list(
                            (item.get("excel_recalculation") or {}).get("calculated_values")
                            or []
                        )) > 4
                    ) else {}),
                    "new_formula_error_cells": list(
                        (item.get("excel_recalculation") or {}).get(
                            "new_formula_error_cells"
                        )
                        or []
                    )[:4] if (item.get("excel_recalculation") or {}).get("status") == "available" else None,
                },
            }
            for item in list(receipt.get("artifacts") or [])[:4]
            if isinstance(item, dict)
        ],
        "factual_blockers": list(receipt.get("factual_blockers") or [])[:4],
        "infrastructure_issues": list(receipt.get("infrastructure_issues") or [])[:2],
        "receipt_truncated": True,
    }
    for key in ("input_version", "execution_base_candidate_id", "previous_usable_candidate_id", "remaining_executions", "check_transition"):
        if key in receipt:
            minimal[key] = receipt[key]
    if receipt.get("declared_contract_delta") is not None:
        minimal["declared_contract_delta"] = receipt["declared_contract_delta"]
    if receipt.get("contract_observations") is not None:
        minimal["contract_observations"] = receipt["contract_observations"]
    watched = receipt.get("watched_workbook_evidence")
    if isinstance(watched, dict):
        minimal["watched_workbook_evidence"] = _compact_watched_evidence(
            watched,
            max_cells=8,
        )
    if receipt.get("observations") is not None:
        minimal["observations"] = _compact_observe_results(receipt.get("observations"))
    if len(json.dumps(minimal, ensure_ascii=False, default=str).encode("utf-8")) <= max_bytes:
        return minimal
    for artifact in minimal.get("artifacts") or []:
        if not isinstance(artifact, dict):
            continue
        recalc = artifact.get("excel_recalculation") or {}
        values = list(recalc.get("calculated_values") or [])
        if len(values) > 1:
            recalc["calculated_values"] = values[:1]
            recalc["calculated_values_truncated"] = True
            recalc["calculated_values_continuation"] = (
                "Read calculated values with table_native: source is the saved workbook path; operations contains method=read with sheet/address arguments and read_state=saved."
            )
    if len(json.dumps(minimal, ensure_ascii=False, default=str).encode("utf-8")) <= max_bytes:
        return minimal
    final = {
        "observation_schema_version": _OBSERVATION_SCHEMA_VERSION,
        "accepted": minimal["accepted"],
        "candidate_id": minimal["candidate_id"],
        "evidence_status": minimal["evidence_status"],
        "factual_blockers": minimal["factual_blockers"][:2],
        "infrastructure_issues": minimal["infrastructure_issues"][:1],
        "receipt_truncated": True,
    }
    for key in ("input_version", "execution_base_candidate_id", "previous_usable_candidate_id", "remaining_executions", "check_transition"):
        if key in minimal:
            final[key] = minimal[key]
    if isinstance(watched, dict):
        final["watched_workbook_evidence"] = _compact_watched_evidence(
            watched,
            max_cells=2,
        )
    if receipt.get("observations") is not None:
        final["observations"] = _compact_observe_results(
            receipt.get("observations"),
            max_items=4,
        )
    if receipt.get("contract_observations") is not None:
        final["contract_observations"] = _compact_contract_observations(
            receipt.get("contract_observations")
        )
    final["excel_recalculation"] = [
        {
            "status": (item.get("excel_recalculation") or {}).get("status"),
            "calculated_values": [
                _public_calculation_fact(value)
                for value in list(
                    (item.get("excel_recalculation") or {}).get("calculated_values"
                    ) or []
                )[:1]
            ],
            **({
                "calculated_values_truncated": True,
                "calculated_values_continuation": (
                    "Read calculated values with table_native: source is the saved workbook path; operations contains method=read with sheet/address arguments and read_state=saved."
                ),
            } if (
                (item.get("excel_recalculation") or {}).get("calculated_values_truncated")
                or len(list(
                    (item.get("excel_recalculation") or {}).get("calculated_values")
                    or []
                )) > 1
            ) else {}),
        }
        for item in list(minimal.get("artifacts") or [])[:4]
        if isinstance(item, dict)
    ]
    return final


def _public_declared_contract_delta(
    observation: dict[str, Any],
) -> dict[str, Any] | None:
    """Expose only exact contradictions in the model's own write declaration.

    Profile hints and semantic guesses are intentionally excluded.  This is a
    compact observation for the model, never a blocker or a correctness score.
    """

    declared = observation.get("declared_effect_observation") or {}
    if str(declared.get("status") or "") != "mismatch":
        return None
    mismatches = [
        _public_change(item)
        for item in list(declared.get("mismatches") or [])[:8]
        if isinstance(item, dict)
    ]
    if not mismatches:
        return None
    return {
        "status": "mismatch",
        "observed_change_count": int(declared.get("observed_change_count") or 0),
        "mismatch_sample_count": len(declared.get("mismatches") or []),
        "mismatches_truncated": bool(declared.get("mismatches_truncated")),
        "observations_truncated": bool(declared.get("observations_truncated")),
        "mismatches": mismatches,
        "authority": (
            "output differences versus model declaration; not proof of direct writes "
            "or business error; total changes also include calculation/style effects"
        ),
    }


def _compact_contract_observations(value: Any) -> dict[str, Any]:
    """Expose only actionable contract conflicts, never a declaration echo."""

    if not isinstance(value, dict):
        return {}
    preserve = value.get("preserve_changes")
    preserve = preserve if isinstance(preserve, dict) else {}
    raw_warnings = [str(item) for item in list(value.get("warnings") or [])]

    def _private_provenance_warning(warning: str) -> bool:
        # This exact category is a source-quote provenance check.  It is
        # retained in the private contract ledger, but it is not actionable
        # workbook feedback.  Do not hide other warnings merely because they
        # contain the word "quote".
        category = warning.split(":", 1)[0].strip().casefold()
        return category == "source_quote_not_found" or category.endswith(
            "_source_quote_not_found"
        )

    visible_warnings = [
        warning for warning in raw_warnings
        if not _private_provenance_warning(warning)
    ]
    warnings = [item[:300] for item in visible_warnings[:8]]
    preserve_count = int(preserve.get("count") or 0)
    if preserve_count == 0 and not warnings:
        return {}

    result: dict[str, Any] = {
        "schema_version": value.get(
            "schema_version", "dataflow.processing.contract_observations.v1"
        ),
        "status": "preserve_conflict" if preserve_count else "advisory_warning",
        "candidate_id": value.get("candidate_id"),
        "authority": (
            "observed before/after changes and protocol warnings only; "
            "not a business-correctness judgment"
        ),
    }
    if preserve_count:
        samples: list[dict[str, Any]] = []
        for item in list(preserve.get("samples") or [])[:4]:
            if not isinstance(item, dict):
                continue
            sample = {
                key: item[key]
                for key in (
                    "workbook",
                    "cell",
                    "sheet",
                    "declared_range",
                    "range",
                    "before",
                    "after",
                    "changed_facets",
                    "reason",
                )
                if key in item
            }
            if "changed_facets" not in sample:
                sample["changed_facets"] = [
                    facet
                    for facet, flag in (
                        ("value", item.get("value_changed")),
                        ("formula", item.get("formula_changed")),
                        ("style", item.get("style_changed")),
                    )
                    if bool(flag)
                ]
            if "reason" not in sample:
                sample["reason"] = str(
                    item.get("code") or "model_declared_preserve_range_changed"
                )
            samples.append(sample)
        result["preserve_changes"] = {
            "count": preserve_count,
            "samples": samples,
            "truncated": bool(
                preserve.get("truncated")
                or len(list(preserve.get("samples") or [])) > 4
            ),
            "unknown_cells_are_not_reported_as_blank": bool(
                preserve.get("unknown_cells_are_not_reported_as_blank", True)
            ),
        }
    if warnings:
        result["warnings"] = warnings
        # The private warning list may contain filtered provenance entries;
        # truncation is computed after filtering so a hidden quote warning
        # cannot make the model believe an actionable warning was omitted.
        result["warnings_truncated"] = len(visible_warnings) > len(warnings)
    return result


def _deduplicate_receipt_calculations(
    receipt: dict[str, Any],
    observations: list[dict[str, Any]],
) -> None:
    """Remove calculated-value copies already present in observations.

    The workbook diff and watch structures carry different before/after
    semantics and are intentionally retained.  Only the same candidate,
    artifact, sheet, and cell calculation fact is removed from the generic
    recalculation sample; the requested observation remains the authoritative
    copy and the removal count is recorded for auditability.
    """

    observed: set[tuple[str, str, str]] = set()
    for item in observations:
        if not isinstance(item, dict):
            continue
        artifact = str(item.get("artifact_name") or "").casefold()
        for fact in list(item.get("cells") or []):
            if not isinstance(fact, dict):
                continue
            if not any(
                key in fact
                for key in ("calculated_value", "calculated_value_present", "calculation_status")
            ):
                continue
            observed.add(
                (
                    artifact,
                    str(fact.get("sheet") or item.get("sheet") or "").casefold(),
                    str(fact.get("cell") or "").casefold(),
                )
            )
        for watched in list(item.get("watched_cells") or []):
            if not isinstance(watched, dict):
                continue
            after = watched.get("after")
            if not isinstance(after, dict) or not any(
                key in after
                for key in ("calculated_value", "calculation_status")
            ):
                continue
            qualified = str(watched.get("cell") or "")
            if "!" in qualified:
                sheet, coordinate = qualified.rsplit("!", 1)
            else:
                sheet, coordinate = str(item.get("sheet") or ""), qualified
            observed.add((artifact, sheet.casefold(), coordinate.casefold()))
    if not observed:
        return
    for artifact in receipt.get("artifacts") or []:
        if not isinstance(artifact, dict):
            continue
        recalculation = artifact.get("excel_recalculation") or {}
        values = list(recalculation.get("calculated_values") or [])
        if not values:
            continue
        artifact_name = str(artifact.get("name") or "").casefold()
        kept: list[dict[str, Any]] = []
        removed = 0
        for value in values:
            if not isinstance(value, dict):
                kept.append(value)
                continue
            cell = str(value.get("cell") or "")
            if "!" in cell:
                sheet, coordinate = cell.rsplit("!", 1)
            else:
                sheet, coordinate = "", cell
            key = (artifact_name, sheet.casefold(), coordinate.casefold())
            if key in observed:
                removed += 1
            else:
                kept.append(value)
        if removed:
            recalculation["calculated_values"] = kept
            recalculation["calculated_values_deduplicated"] = removed


def _public_capture_facts(
    event: Any,
    *,
    private_root: str | Path = "",
) -> dict[str, Any]:
    """Project durable process-capture facts without exposing private paths."""

    capture = event.get("output_capture") if isinstance(event, dict) else None
    if not isinstance(capture, dict):
        return {}
    result: dict[str, Any] = {}
    for key in ("capture_complete", "truncated"):
        if isinstance(capture.get(key), bool):
            result[key] = capture[key]
    for key in ("stdout_bytes", "stderr_bytes"):
        if isinstance(capture.get(key), int):
            result[key] = max(0, capture[key])
    if capture.get("capture_error"):
        result["capture_error"] = _public_runtime_text(
            capture.get("capture_error"), private_root=private_root, limit=240
        )
    return result


def _attach_execution_output(
    receipt: dict[str, Any], observation: dict[str, Any],
    transport: ObservationTransport, *, owner_root: Path,
) -> dict[str, Any]:
    """Make already captured edit output retrievable, never execute or reread a workbook.

    Keep short tails inline. Only output not fully represented by those tails
    gets an immutable snapshot in the existing transport. Capture paths come
    from the execution owner, never tool arguments, and must stay inside its
    candidate directory with no symlink/junction traversal.
    """
    execution = observation.get('execution') or {}
    evidence = execution.get('execution_evidence') or {}
    visible = receipt.get('execution')
    if not isinstance(evidence, dict) or not isinstance(visible, dict):
        return receipt
    omitted = [name for name in ('stdout', 'stderr')
               if isinstance(evidence.get(name + '_bytes'), int)
               and evidence[name + '_bytes'] > len(str(visible.get(name + '_tail') or '').encode('utf8'))]
    if not omitted:
        return receipt
    result = deepcopy(receipt)
    output = result['execution']['output_continuation'] = {'available': False}
    for name in omitted:
        result['execution'][name + '_delivery_complete'] = False
    try:
        root = Path(owner_root).resolve(strict=True)
        probe = Path(observation['probe_dir'])
        if not probe.is_absolute() or not probe.resolve(strict=True).is_relative_to(root):
            raise ValueError('capture outside execution owner')
        snapshot = {'kind': 'execution_output', 'candidate_id': receipt.get('candidate_id'),
                    'input_version': observation.get('input_version'),
                    'capture_complete': evidence.get('capture_complete')}
        for name in omitted:
            path = Path(evidence[name + '_file'])
            if not path.is_absolute() or not path.resolve(strict=True).is_relative_to(probe.resolve()):
                raise ValueError('capture outside candidate')
            cursor = path
            while cursor != root:
                if cursor.is_symlink() or getattr(cursor, 'is_junction', lambda: False)():
                    raise ValueError('linked capture path')
                if cursor == cursor.parent:
                    raise ValueError('capture is not lexically inside owner')
                cursor = cursor.parent
            if not path.is_file():
                raise ValueError('capture is not a regular file')
            text, truncated, size = _read_capture(path, limit=_MAX_PERSIST_OUTPUT_BYTES)
            if size != path.stat().st_size or size != evidence[name + '_bytes']:
                raise ValueError('capture size changed or could not be read')
            public = _public_runtime_text(text, private_root=probe, limit=len(text))
            snapshot.update({name: public, name + '_bytes': size,
                             name + '_stored_text_complete': not truncated,
                             name + '_complete': not truncated and evidence.get('capture_complete') is True,
                             name + '_redacted': public != text})
        page = transport.publish(snapshot)
        output.update(available=True, tool='read_observation',
                      arguments={'observation_id': page['observation_id'], 'pointer': '', 'offset': 0},
                      note='Saved process output, not a workbook read or another execution.')
    except (OSError, ValueError, KeyError, TypeError):
        logging.getLogger(__name__).exception('Captured execution output could not be published')
        output.update(code='execution_output_unavailable', origin='harness', model_actionable=False)
    return result


def _public_execution_event(event: Any) -> dict[str, Any]:
    """Project stage/ownership facts without leaking private lifecycle data."""

    if not isinstance(event, dict) or not event:
        return {}
    public: dict[str, Any] = {}
    for key in (
        "schema_version", "stage", "code", "state", "origin",
        "model_actionable", "termination_kind", "recovery_action",
        "safe_to_retry", "elapsed_seconds", "timeout_seconds",
        "side_effects", "recovery",
    ):
        if key in event:
            public[key] = event[key]
    effects = event.get("effects")
    if isinstance(effects, dict):
        public["effects"] = {
            key: effects[key]
            for key in ("request", "session", "script")
            if key in effects
        }
    evidence = event.get("cause_evidence")
    if isinstance(evidence, dict):
        # These are bounded timing/process facts; owner paths, handles and
        # cleanup tokens stay private to the execution owner.
        public["cause_evidence"] = {
            key: evidence[key]
            for key in (
                "deadline_exceeded", "activity_elapsed_seconds",
                "controlled_wait_seconds", "total_elapsed_seconds",
                "timing_complete", "process_terminated",
                "retry_safety_owner", "retry_safety_confirmed",
            )
            if key in evidence
        }
    return public


def _public_candidate_receipt(
    observation: dict[str, Any],
    *,
    workbook_evidence: dict[str, Any] | None = None,
    observations: list[dict[str, Any]] | None = None,
    calculation_query_hint: str | None = None,
) -> dict[str, Any]:
    """Project private audit data into one small, path-free decision delta."""

    if not observation.get("accepted"):
        private_root = observation.get("probe_dir") or ""
        rejected: dict[str, Any] = {
            "observation_schema_version": _OBSERVATION_SCHEMA_VERSION,
        }
        for key in (
            "accepted",
            "reason",
            "error",
            "message",
            "required_markers",
            "expected_base_candidate_id",
            "candidate_id",
            "recovery_status",
            "logical_candidate_consumed",
            "remaining_executions",
        ):
            value = observation.get(key)
            if value in (None, ""):
                continue
            rejected[key] = (
                _public_runtime_text(value, private_root=private_root, limit=800)
                if isinstance(value, str)
                else value
            )
        execution = observation.get("execution") or {}
        event = execution.get("execution_event") if isinstance(execution, dict) else {}
        if isinstance(event, dict) and event:
            rejected["execution_interruption"] = _public_execution_event(event)
            capture = _public_capture_facts(event, private_root=private_root)
            if capture:
                rejected["execution_interruption"]["output_capture"] = capture
            rejected["message"] = (
                "The runtime interrupted this physical execution. The logical "
                "candidate was not consumed; do not change the script unless a "
                "later result identifies a model-actionable error."
            )
        contract_facts = _compact_contract_observations(observation.get("contract_observations"))
        if contract_facts:
            rejected["contract_observations"] = contract_facts
        return _ordered_candidate_receipt(rejected)
    private_root = observation.get("probe_dir") or ""
    execution = observation.get("execution") or {}
    execution_event = execution.get("execution_event") if isinstance(execution, dict) else {}
    capture_facts = _public_capture_facts(execution_event, private_root=private_root)
    public_event = _public_execution_event(execution_event)
    artifacts: list[dict[str, Any]] = []
    for artifact in observation.get("artifacts") or []:
        if not isinstance(artifact, dict):
            continue
        workbook_diff = artifact.get("workbook_diff") or {}
        excel_recalculation = artifact.get("excel_recalculation") or {}
        workbook_operations = artifact.get("workbook_operations") or {}
        workbook_state = _public_workbook_state(workbook_operations.get("state"))
        sampled_changed_ranges = _coalesced_changed_ranges(workbook_diff.get("changed_cells"))
        complete_changed_ranges = workbook_diff.get("changed_ranges")
        changed_ranges = (
            list(complete_changed_ranges)
            if isinstance(complete_changed_ranges, list)
            else sampled_changed_ranges
        )
        calculated_values = list(excel_recalculation.get("calculated_values") or [])
        recalculation_payload: dict[str, Any] = {
            "status": str(excel_recalculation.get("status") or "not_attempted"),
            "new_formula_error_cells": [
                str(item)[:120]
                for item in list(excel_recalculation.get("new_formula_error_cells") or [])[:8]
            ] if excel_recalculation.get("status") == "available" else None,
            "calculated_values": [
                _public_calculation_fact(item) for item in calculated_values[:4]
            ],
            "reason": str(excel_recalculation.get("reason") or "")[:200],
            **{key: excel_recalculation[key] for key in (
                "candidate_calculation", "baseline_calculation", "error_comparison_available"
            ) if key in excel_recalculation},
        }
        if (
            excel_recalculation.get("calculated_values_truncated")
            or len(calculated_values) > 4
        ):
            recalculation_payload["calculated_values_truncated"] = True
            recalculation_payload["calculated_values_continuation"] = (
                "Read calculated values with table_native: source is the saved workbook path; operations contains method=read with sheet/address arguments and read_state=saved."
            )
        artifacts.append(
            {
                "name": str(artifact.get("name") or "")[:160],
                "kind": str(artifact.get("kind") or ""),
                "readable": bool(artifact.get("readable")),
                "size_bytes": int(artifact.get("size_bytes") or 0),
                **({"error": _public_runtime_text(artifact["error"],
                        private_root=private_root, limit=800)} if artifact.get("error") else {}),
                **({"new_chart_axis_reference_issues": artifact["new_chart_axis_reference_issues"][:8]}
                   if artifact.get("new_chart_axis_reference_issues") else {}),
                "operation_events": list(
                    workbook_operations.get("operation_events")
                    or workbook_operations.get("operations")
                    or []
                )[:16],
                "operation_events_complete": len(
                    workbook_operations.get("operation_events")
                    or workbook_operations.get("operations")
                    or []
                ) <= 16 and not bool(workbook_operations.get("finalization")),
                **({"operation_events_scope": "native_session_history_not_all_script_edits"}
                   if workbook_operations.get("finalization") else {}),
                **({"workbook_state": workbook_state} if workbook_state is not None else {}),
                "workbook_diff": {
                    "changed_cell_count": workbook_diff.get("changed_cell_count"),
                    "value_change_count": workbook_diff.get("value_change_count"),
                    "style_change_count": workbook_diff.get("style_change_count"),
                    "formula_change_count": workbook_diff.get("formula_change_count"),
                    "change_kind_counts": workbook_diff.get("change_kind_counts"),
                    "changed_sheet_summary": [
                        _public_change(item)
                        for item in list(workbook_diff.get("changed_sheet_summary") or [])[:6]
                    ],
                    "changed_ranges": changed_ranges,
                    "changed_range_count": workbook_diff.get(
                        "changed_range_count", len(changed_ranges)
                    ),
                    "changed_ranges_truncated": bool(
                        workbook_diff.get("changed_ranges_truncated")
                        or workbook_diff.get("scan_truncated")
                        or (isinstance(complete_changed_ranges, list)
                            and workbook_diff.get("changed_range_count", len(changed_ranges)) > len(changed_ranges))
                    ),
                    "changed_ranges_complete": bool(
                        isinstance(complete_changed_ranges, list)
                        and workbook_diff.get("changed_ranges_complete") is True
                        and not workbook_diff.get("scan_truncated")
                        and not workbook_diff.get("changed_ranges_truncated")
                    ),
                    "changed_cells": [
                        _public_change(item)
                        for item in list(workbook_diff.get("changed_cells") or [])[:8]
                    ],
                    "changed_cells_truncated": bool(
                        workbook_diff.get("scan_truncated")
                        or workbook_diff.get("changed_cell_samples_truncated")
                        or workbook_diff.get("changed_cells_truncated")
                        or len(workbook_diff.get("changed_cells") or []) > 8
                    ),
                    "proven_formula_issues": [
                        _public_change(item)
                        for item in list(workbook_diff.get("proven_formula_issues") or [])[:4]
                    ],
                },
                "excel_recalculation": recalculation_payload,
            }
        )
    receipt = {
        "observation_schema_version": _OBSERVATION_SCHEMA_VERSION,
        "accepted": True,
        "candidate_id": str(observation.get("candidate_id") or ""),
        "evidence_status": str(observation.get("evidence_status") or ""),
        "execution": {
            "ok": bool(execution.get("ok")),
            "returncode": execution.get("returncode"),
            "stdout_tail": _public_runtime_text(
                execution.get("stdout_tail"), private_root=private_root, limit=240
            ),
            "stderr_tail": _public_runtime_text(
                execution.get("stderr_tail"), private_root=private_root, limit=800
            ),
            **({"output_capture": capture_facts} if capture_facts else {}),
            **({"execution_event": public_event} if public_event else {}),
        },
        "artifacts": artifacts,
        "factual_blockers": [
            str(item)[:200] for item in observation.get("factual_blockers") or []
        ][:10],
        "infrastructure_issues": [
            str(item)[:240] for item in observation.get("infrastructure_issues") or []
        ][:4],
        "receipt_policy": (
            "execution, artifact, changed-range, and recalculation facts only; semantic and "
            "scope heuristics remain private audit data"
        ),
    }
    if receipt["evidence_status"] == "verified" and any(
        (item.get("excel_recalculation") or {}).get("status") in {"failed", "unavailable"}
        for item in artifacts
    ):
        receipt["evidence_status"] = "calculation_unverified"
        if not receipt["infrastructure_issues"]:
            receipt["infrastructure_issues"] = ["excel_recalculation_unknown: calculation did not complete"]
    if "input_version" in observation:
        receipt["input_version"] = observation["input_version"]
        if not execution.get("ok"):
            receipt["previous_usable_candidate_id"] = observation.get("previous_usable_candidate_id", "")
    if observation.get("execution_base_candidate_id"):
        receipt["execution_base_candidate_id"] = observation["execution_base_candidate_id"]
    else:
        # Old saved observations retain their original public contract.
        receipt["base_candidate_id"] = str(observation.get("base_candidate_id") or "")
    if isinstance(observation.get("remaining_executions"), int):
        receipt["remaining_executions"] = max(0, observation["remaining_executions"])
    transition = observation.get("check_transition")
    if isinstance(transition, dict) and transition.get("checks"):
        receipt["check_transition"] = transition
    contract_delta = _public_declared_contract_delta(observation)
    if contract_delta is not None:
        receipt["declared_contract_delta"] = contract_delta
    if workbook_evidence is not None:
        receipt["watched_workbook_evidence"] = workbook_evidence
    if observations is not None:
        receipt["observations"] = observations
    contract_facts = _compact_contract_observations(observation.get("contract_observations"))
    if contract_facts:
        receipt["contract_observations"] = contract_facts
    fitted = _fit_candidate_receipt(receipt)
    if "observations" in fitted:
        # Only delivered facts can replace a default calculation sample.
        # Internal observations may have been omitted by transport fitting.
        _deduplicate_receipt_calculations(fitted, fitted["observations"])
        fitted["observations"] = _strip_observation_private_fields(
            fitted.get("observations")
        )
    if calculation_query_hint:
        # Only change this projector's own continuation guidance. Keep every
        # value, state, error, identity and truncation fact intact; old public
        # callers that do not bind a tool surface retain their existing ABI.
        for artifact in fitted.get("artifacts") or []:
            recalculation = artifact.get("excel_recalculation") if isinstance(artifact, dict) else None
            if isinstance(recalculation, dict) and "calculated_values_continuation" in recalculation:
                recalculation["calculated_values_continuation"] = calculation_query_hint
    return fitted


def _select_receipt_detail(receipt: dict[str, Any], detail: str,
                           transport: ObservationTransport) -> dict[str, Any]:
    """Summary-first for both preferences; full automatic details remain durable.

    Requested observations and actionable failure evidence are never deferred.
    The legacy full preference means all diagnostics remain retrievable, not that
    the first model response must inline them. No new detail-selection vocabulary.
    """
    if not receipt.get("accepted"):
        return receipt
    if (receipt.get("execution") or {}).get("ok") is False:
        return receipt
    # A nonterminal infrastructure notice must stay visible, but is not a
    # request for every automatic formula/source comparison. The deep copy
    # below preserves the complete notice and calculation status; concrete
    # execution/artifact/formula failures still take the full-evidence paths.
    if receipt.get("factual_blockers"):
        return receipt
    for artifact in receipt.get("artifacts", []):
        calc = artifact.get("excel_recalculation") or {}
        diff = artifact.get("workbook_diff") or {}
        if (artifact.get("readable") is False or artifact.get("error")
                or artifact.get("new_chart_axis_reference_issues")
                or diff.get("proven_formula_issues")
                or calc.get("new_formula_error_cells")
                or calc.get("status") in {"failed", "unavailable"}):
            return receipt
    summary = deepcopy(receipt)
    for artifact in summary.get("artifacts", []):
        artifact.pop("workbook_state", None)
        diff = artifact.get("workbook_diff") or {}
        for change in diff.get("changed_cells", []):
            # Concrete before/after and changed facets remain inline. The
            # supplementary formula/source comparison is selectable in full.
            change.pop("formula_comparison", None)
        ranges = diff.get("changed_ranges", [])
        if len(ranges) > 12:
            diff["changed_ranges"] = ranges[:12]
            diff["changed_ranges_truncated"] = True
            diff["changed_ranges_complete"] = False
    if summary == receipt:
        return receipt
    reference = transport.store({
        **{key: receipt[key] for key in ("candidate_id", "input_version") if key in receipt},
        "artifacts": receipt["artifacts"],
    })
    if "persistence_warning" in reference:
        # Do not replace inline evidence with a non-durable reference.
        return {**receipt, "persistence_warning": reference["persistence_warning"]}
    summary["automatic_details"] = {
        "tool": "read_observation",
        "arguments": {"observation_id": reference["observation_id"], "pointer": "/artifacts"},
    }
    return summary if _public_json_size(summary) < _public_json_size(receipt) else receipt


async def _stop_after_explicit_submission(session):
    """Request CLI interruption only after the owner has persisted submission.

    Standalone tool users need not install a callback. Failure falls back to
    the existing response-drain boundary; it never invalidates the artifact.
    """
    callback = getattr(session, "_on_explicit_submission", None)
    event = session.pending_submission() if session is not None else None
    if not callable(callback) or not isinstance(event, dict) or event.get("status") != "ready":
        return
    session._submission_stop_result = {"status": "interrupt_requested_before_tool_return"}
    try:
        await asyncio.wait_for(callback(), timeout=5)
        session._submission_stop_result = {"status": "interrupted_before_tool_return"}
    except Exception as exc:
        session._submission_stop_result = {"status": "drain_fallback", "exception_type": type(exc).__name__}
        logging.getLogger(__name__).warning("Submission stop control failed (%s); using existing drain boundary", type(exc).__name__)


def build_processing_mcp_server(
    workspace_root: str | Path,
    *,
    candidate_probe_session: CandidateProbeSession | None = None,
    activity_tracker: Any = None,
    as_tool_definitions: bool = False,
):
    """Build the core registry used by the workspace reader process.

    Direct callers receive the very same schema/handler objects; they do not
    recreate readers, execution admission, candidate owners or submission.
    """
    def finish_tools(tools):
        tracked = _track_tool_activity(
            tools, activity_tracker if activity_tracker is not None else candidate_probe_session,
        )
        if as_tool_definitions:
            return tracked
        return create_sdk_mcp_server(name="table_processing", tools=tracked)

    root = Path(workspace_root).resolve()
    # Guidance follows the registered surface, not a legacy tool alias. These
    # strings change no schema, query dispatch, read scope or execution policy.
    candidate_python_hint = (
        "run_python(code=...) on the saved workbook path"
    )
    # Candidate execution registers immutable, hash-bound calculated copies in
    # its evidence store. Queries must reuse that same store; a fresh store
    # would falsely report missing caches immediately after successful Excel
    # calculation and send the model through a no-op recalculation loop.
    workbook_evidence_store = getattr(candidate_probe_session, "workbook_evidence_store", None)
    if workbook_evidence_store is None:
        workbook_evidence_store = WorkbookEvidenceStore()
    inspected_workbook_sheets: set[tuple[str, str, str]] = set()
    probe_root = getattr(candidate_probe_session, "probe_root", None)
    observation_transport = ObservationTransport(
        Path(probe_root) / "observations" if probe_root else None,
        model_text_budget=as_tool_definitions,
    )
    # Reader handlers normally encode their result for a direct MCP call.  A
    # unified inspect_table fan-out calls those handlers internally; use this
    # context flag to keep that internal hop as raw JSON and let the outer
    # inspect_table/execute_candidate response perform the single public
    # paging decision.  ContextVar keeps concurrent MCP requests isolated.
    raw_reader_response: ContextVar[bool] = ContextVar(
        "tableflow_raw_reader_response", default=False
    )
    # Internal-only bridge from ``run_python`` to the shared candidate owner.
    # These context variables never appear in the MCP schema, so a model cannot
    # claim trusted source text or alter another request's timeout.
    core_model_source: ContextVar[str | None] = ContextVar(
        "tableflow_core_model_source", default=None
    )
    core_execution_timeout: ContextVar[int | None] = ContextVar(
        "tableflow_core_execution_timeout", default=None
    )
    core_terminal_intent: ContextVar[bool] = ContextVar(
        "tableflow_core_terminal_intent", default=False
    )
    core_execution_seed: ContextVar[dict[str, Any] | None] = ContextVar(
        "tableflow_core_execution_seed", default=None
    )
    core_scratch_snapshot: ContextVar[dict[str, Any] | None] = ContextVar(
        "tableflow_core_scratch_snapshot", default=None
    )


    def _json_public(value: Any) -> Any:
        """Convert tool output to finite, loss-aware JSON without ``str`` NaN."""

        if isinstance(value, dict):
            return {str(key): _json_public(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [_json_public(item) for item in value]
        try:
            json.dumps(value, allow_nan=False)
            return value
        except (TypeError, ValueError):
            return json_safe(value)

    def _ok(payload: Any) -> dict[str, Any]:
        public = _json_public(payload)
        public = unify_continuations(public)
        if raw_reader_response.get():
            return {
                "content": [{
                    "type": "text",
                    "text": json.dumps(
                        public,
                        ensure_ascii=False,
                        allow_nan=False,
                        separators=(",", ":"),
                    ),
                }]
            }
        public = _deduplicate_model_response_facts(public)
        text = observation_transport.encode_reply(public)
        return {"content": [{"type": "text", "text": text}]}

    def _err(
        message: str,
        *,
        code: str = "invalid_request",
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        # Preserve the historical human-readable ERROR text while exposing a
        # machine-readable envelope to clients that support structured MCP
        # content.  The two views carry the same fact; neither guesses a
        # workbook target or silently repairs a malformed request.
        error = {
            "schema_version": "tableflow.processing.error.v1",
            "error": {
                "code": str(code),
                "message": str(message),
                "details": dict(details or {}),
            },
        }
        public_details = _json_public(dict(details or {}))
        detail_text = ""
        if public_details:
            try:
                detail_text = " details=" + json.dumps(
                    public_details,
                    ensure_ascii=False,
                    allow_nan=False,
                    separators=(",", ":"),
                    default=str,
                )[:2400]
            except Exception:
                detail_text = ""
        return {
            # Some SDK transports discard structuredContent. Keep a bounded,
            # redacted actionable core in the text block as well; the complete
            # bounded receipt remains in structuredContent/continuation.
            "content": [{"type": "text", "text": f"ERROR [{code}]: {message}{detail_text}"}],
            "isError": True,
            "structuredContent": _json_public(error),
        }


    def _validate_args(args: Any, allowed: set[str]) -> dict[str, Any] | None:
        """Reject unknown top-level fields before a handler can ignore them.

        JSON-schema validation is not guaranteed for every MCP transport (and
        older clients send arguments directly to the handler), so the runtime
        repeats this small boundary check.  It keeps compatibility explicit:
        only fields in the published tool schema are accepted, while nested
        operation-specific validation remains in the corresponding handler.
        """

        if not isinstance(args, dict):
            return _err(
                "tool arguments must be a JSON object",
                code="invalid_envelope",
                details={"expected": "object", "actual": type(args).__name__},
            )
        unknown = sorted((key for key in args if key not in allowed), key=str)
        if unknown:
            return _err(
                "unknown tool parameter(s): " + ", ".join(map(str, unknown)),
                code="unknown_parameter",
                details={"unknown": [str(key) for key in unknown], "allowed": sorted(allowed)},
            )
        return None

    def _validate_text_args(
        args: dict[str, Any],
        *,
        required: tuple[str, ...] = (),
        optional: tuple[str, ...] = (),
    ) -> dict[str, Any] | None:
        """Apply the same non-coercing string rule to model-facing fields."""

        for name in required:
            value = args.get(name)
            if not isinstance(value, str) or not value.strip():
                return _err(
                    f"{name} must be a non-empty string",
                    code="invalid_type",
                    details={"parameter": name, "expected": "non-empty string"},
                )
        for name in optional:
            value = args.get(name)
            if value is not None and not isinstance(value, str):
                return _err(
                    f"{name} must be a string when supplied",
                    code="invalid_type",
                    details={"parameter": name, "expected": "string"},
                )
        return None

    def _validate_object_list(
        value: Any,
        name: str,
        *,
        allowed: set[str],
        required: set[str] | None = None,
        maximum: int | None = None,
    ) -> str | None:
        """Validate an array of protocol records without coercing fields."""

        if value is None:
            return None
        if not isinstance(value, list):
            return f"{name} must be an array when supplied"
        if maximum is not None and len(value) > maximum:
            return f"{name} supports at most {maximum} items"
        for index, item in enumerate(value):
            if not isinstance(item, dict):
                return f"{name}[{index}] must be an object"
            unknown = sorted((key for key in item if key not in allowed), key=str)
            if unknown:
                return (
                    f"{name}[{index}] has unknown field(s): "
                    + ", ".join(map(str, unknown))
                )
            missing = sorted((required or set()) - set(item))
            if missing:
                return f"{name}[{index}] is missing required field(s): {', '.join(missing)}"
        return None

    def _safe_path(path: str) -> Path | None:
        candidate = _resolve_workspace_path(path, root)
        if candidate is None:
            return None
        return candidate if candidate.exists() else None

    def _capture_active_workbook_identity(path: str | Path) -> None:
        """Bind this observation to the exact file resolved by its reader."""
        scope = _ACTIVE_WORKBOOK_READ_SCOPE.get()
        if scope is not None:
            scope.capture(path)

    def _inspection_path(
        args: dict[str, Any],
    ) -> tuple[Path | None, str, str]:
        def _available_bound_files() -> list[str]:
            try:
                return sorted(
                    item.name
                    for item in root.iterdir()
                    if item.is_file() and item.suffix.casefold() in _TABULAR_SUFFIXES
                )[:32]
            except OSError:
                return []

        for name in ("candidate_id", "path", "artifact_name"):
            if args.get(name) is not None and not isinstance(args.get(name), str):
                return None, "", f"{name} must be a string"
        raw_candidate_id = args.get("candidate_id")
        raw_path = args.get("path")
        raw_artifact_name = args.get("artifact_name")
        candidate_id = raw_candidate_id if isinstance(raw_candidate_id, str) and raw_candidate_id.strip() else ""
        explicit_path = raw_path if isinstance(raw_path, str) and raw_path.strip() else ""
        artifact_name = raw_artifact_name if isinstance(raw_artifact_name, str) and raw_artifact_name.strip() else ""
        if candidate_id and explicit_path and artifact_name:
            return (
                None,
                candidate_id,
                "provide candidate_id with artifact_name, or path alone; path and candidate artifact selectors are ambiguous",
            )
        if candidate_id and explicit_path and not artifact_name:
            return (
                None,
                candidate_id,
                "candidate_id and path cannot be combined; use artifact_name to select a candidate artifact",
            )
        if not candidate_id:
            if artifact_name:
                return None, "", "artifact_name requires candidate_id"
            if not explicit_path:
                files = _available_bound_files()
                # No latest-candidate inference: an omitted input selector is
                # resolved only when exactly one public tabular file is bound.
                if len(files) != 1:
                    return (None, "", "path is required for a public input; available files: "
                            + ", ".join(files))
                explicit_path = files[0]
            resolved = _safe_path(explicit_path)
            if resolved is None:
                return (
                    None,
                    "",
                    f"requested path {explicit_path!r} is not a bound readable file; "
                    "available files: " + ", ".join(_available_bound_files()),
                )
            _capture_active_workbook_identity(resolved)
            return resolved, "", ""
        if candidate_probe_session is None:
            return None, candidate_id, "candidate inspection is unavailable in this session"
        file_path, error = candidate_probe_session.resolve_candidate_artifact(
            candidate_id,
            artifact_name,
        )
        if file_path is not None:
            _capture_active_workbook_identity(file_path)
        return file_path, candidate_id, error

    def _sheet_role(file_path: Path, sheet_name: str) -> SheetRole:
        return _unrestricted_product_sheet_role(sheet_name)


    def _load_table(path: str, sheet: str | None = None) -> pd.DataFrame | None:
        file_path = _safe_path(path)
        if file_path is None:
            return None
        suffix = file_path.suffix.lower()
        try:
            if suffix == ".csv":
                return pd.read_csv(file_path)
            if suffix == ".tsv":
                return pd.read_csv(file_path, sep="\t")
            if suffix in {".xlsx", ".xlsm", ".xltx", ".xltm"}:
                workbook = load_workbook(file_path, data_only=False, read_only=True, keep_links=False)
                try:
                    selected_sheet = sheet or workbook.sheetnames[0]
                    if _sheet_role(file_path, selected_sheet).is_isolated:
                        return pd.DataFrame()
                finally:
                    workbook.close()
                return pd.read_excel(file_path, sheet_name=sheet or 0)
            if suffix == ".xls":
                return pd.read_excel(file_path, sheet_name=sheet or 0)
            if suffix == ".json":
                return pd.read_json(file_path)
            if suffix in {".jsonl", ".ndjson"}:
                return pd.read_json(file_path, lines=True)
            if suffix == ".parquet":
                return pd.read_parquet(file_path)
        except Exception:
            return None
        return None

    def _frame_summary(df: pd.DataFrame, *, head_rows: int = 5) -> dict[str, Any]:
        columns = []
        for column in df.columns:
            series = df[column]
            record: dict[str, Any] = {
                "name": str(column),
                "dtype": str(series.dtype),
                "non_null": int(series.notna().sum()),
                "nulls": int(series.isna().sum()),
                "unique": int(series.nunique(dropna=True)),
            }
            if pd.api.types.is_numeric_dtype(series):
                record["min"] = None if series.isna().all() else float(series.min())
                record["max"] = None if series.isna().all() else float(series.max())
            columns.append(record)
        return {
            "rows": int(len(df)),
            "columns": columns,
            "head": df.head(head_rows).astype(str).to_dict(orient="records"),
        }


    @tool(
        "list_input_files",
        "List copied public inputs available inside the SDK workspace.",
        {"type": "object", "properties": {}, "additionalProperties": False},
    )
    async def list_input_files(args: dict[str, Any]) -> dict[str, Any]:
        invalid = _validate_args(args, set())
        if invalid is not None:
            return invalid
        del args
        records = []
        for file_path in sorted(root.iterdir()):
            if file_path.is_file():
                records.append(
                    {
                        "name": file_path.name,
                        "suffix": file_path.suffix.lower(),
                        "size_bytes": file_path.stat().st_size,
                    }
                )
        return _ok({"files": records})

    @tool(
        "describe_tabular_input",
        "Describe a tabular input file with schema, null counts, unique counts, and a short head preview.",
        {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "sheet": {"type": "string"},
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    )
    async def describe_tabular_input(args: dict[str, Any]) -> dict[str, Any]:
        invalid = _validate_args(args, {"path", "sheet"})
        if invalid is not None:
            return invalid
        invalid = _validate_text_args(args, required=("path",), optional=("sheet",))
        if invalid is not None:
            return invalid
        df = _load_table(str(args.get("path") or ""), str(args.get("sheet") or "") or None)
        if df is None:
            return _err(f"cannot load tabular input: {args.get('path')}")
        return _ok(_frame_summary(df))

    @tool(
        "preview_rows",
        (
            "Preview an explicit page from a tabular input. Small tables can be returned in one call; "
            "large results include exact returned-window and continuation offsets instead of silently "
            "clamping the request. start_row and start_column are 1-based."
        ),
        {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "sheet": {"type": "string"},
                "rows": {"type": "integer", "minimum": 1},
                "cols": {"type": "integer", "minimum": 1},
                "start_row": {"type": "integer", "minimum": 1},
                "start_column": {"type": "integer", "minimum": 1},
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    )
    async def preview_rows(args: dict[str, Any]) -> dict[str, Any]:
        invalid = _validate_args(
            args,
            {"path", "sheet", "rows", "cols", "start_row", "start_column"},
        )
        if invalid is not None:
            return invalid
        invalid = _validate_text_args(args, required=("path",), optional=("sheet",))
        if invalid is not None:
            return invalid
        df = _load_table(str(args.get("path") or ""), str(args.get("sheet") or "") or None)
        if df is None:
            return _err(f"cannot load tabular input: {args.get('path')}")
        parsed: dict[str, int | None] = {}
        for name, default, minimum in (
            ("start_row", 1, 1),
            ("start_column", 1, 1),
            ("rows", 8, 1),
        ):
            parsed[name], error = _request_int(args, name, default=default, minimum=minimum)
            if error:
                return _err(error, code="invalid_integer", details={"parameter": name})
        if args.get("cols") is not None:
            parsed["cols"], error = _request_int(args, "cols", default=1, minimum=1)
            if error:
                return _err(error, code="invalid_integer", details={"parameter": "cols"})
        return _ok(
            _bounded_frame_preview(
                df,
                start_row=int(parsed["start_row"]),
                start_column=int(parsed["start_column"]),
                rows=int(parsed["rows"]),
                columns=(
                    int(parsed["cols"])
                    if args.get("cols") is not None
                    else None
                ),
            )
        )

    @tool(
        "column_stats",
        "Return lightweight statistics for one column.",
        {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "column": {"type": "string"},
                "sheet": {"type": "string"},
            },
            "required": ["path", "column"],
            "additionalProperties": False,
        },
    )
    async def column_stats(args: dict[str, Any]) -> dict[str, Any]:
        invalid = _validate_args(args, {"path", "column", "sheet"})
        if invalid is not None:
            return invalid
        invalid = _validate_text_args(args, required=("path", "column"), optional=("sheet",))
        if invalid is not None:
            return invalid
        df = _load_table(str(args.get("path") or ""), str(args.get("sheet") or "") or None)
        if df is None:
            return _err(f"cannot load tabular input: {args.get('path')}")
        column = str(args.get("column") or "")
        if column not in df.columns:
            return _err(f"missing column: {column}")
        series = df[column]
        payload: dict[str, Any] = {
            "column": column,
            "dtype": str(series.dtype),
            "rows": int(len(series)),
            "non_null": int(series.notna().sum()),
            "nulls": int(series.isna().sum()),
            "unique": int(series.nunique(dropna=True)),
            "sample_values": [str(value) for value in series.dropna().head(8).tolist()],
        }
        if pd.api.types.is_numeric_dtype(series):
            numeric = pd.to_numeric(series, errors="coerce")
            payload.update(
                {
                    "min": None if numeric.isna().all() else float(numeric.min()),
                    "max": None if numeric.isna().all() else float(numeric.max()),
                    "mean": None if numeric.isna().all() else float(numeric.mean()),
                    "std": None if numeric.isna().all() else float(numeric.std()),
                }
            )
        return _ok(payload)

    @tool(
        "value_counts",
        "Return top-k value counts for one column.",
        {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "column": {"type": "string"},
                "sheet": {"type": "string"},
                "top_k": {"type": "integer", "minimum": 1, "maximum": 50},
            },
            "required": ["path", "column"],
            "additionalProperties": False,
        },
    )
    async def value_counts(args: dict[str, Any]) -> dict[str, Any]:
        invalid = _validate_args(args, {"path", "column", "sheet", "top_k"})
        if invalid is not None:
            return invalid
        invalid = _validate_text_args(args, required=("path", "column"), optional=("sheet",))
        if invalid is not None:
            return invalid
        top_k, error = _request_int(args, "top_k", default=20, minimum=1, maximum=50)
        if error:
            return _err(error, code="invalid_integer", details={"parameter": "top_k"})
        df = _load_table(str(args.get("path") or ""), str(args.get("sheet") or "") or None)
        if df is None:
            return _err(f"cannot load tabular input: {args.get('path')}")
        column = str(args.get("column") or "")
        if column not in df.columns:
            return _err(f"missing column: {column}")
        counts = df[column].value_counts(dropna=False).head(int(top_k))
        return _ok(
            {
                "column": column,
                "rows": [{"value": str(key), "count": int(value)} for key, value in counts.items()],
            }
        )

    @tool(
        "infer_join_keys",
        "Infer likely exact join keys across two tabular inputs using column-name overlap and distinct-value overlap.",
        {
            "type": "object",
            "properties": {
                "left_path": {"type": "string"},
                "right_path": {"type": "string"},
            },
            "required": ["left_path", "right_path"],
            "additionalProperties": False,
        },
    )
    async def infer_join_keys(args: dict[str, Any]) -> dict[str, Any]:
        invalid = _validate_args(args, {"left_path", "right_path"})
        if invalid is not None:
            return invalid
        invalid = _validate_text_args(args, required=("left_path", "right_path"))
        if invalid is not None:
            return invalid
        left = _load_table(str(args.get("left_path") or ""))
        right = _load_table(str(args.get("right_path") or ""))
        if left is None or right is None:
            return _err("cannot load one or both tabular inputs")
        candidates = []
        right_columns = {str(column).strip().lower(): str(column) for column in right.columns}
        for left_column in left.columns:
            left_name = str(left_column)
            normalized = left_name.strip().lower()
            if normalized not in right_columns:
                continue
            right_name = right_columns[normalized]
            left_values = set(left[left_column].dropna().astype(str).head(500).tolist())
            right_values = set(right[right_name].dropna().astype(str).head(500).tolist())
            overlap = len(left_values & right_values)
            score = 1.0 if overlap else 0.5
            candidates.append(
                {
                    "left_column": left_name,
                    "right_column": right_name,
                    "overlap_count": overlap,
                    "score": score,
                }
            )
        candidates.sort(key=lambda item: (-float(item["score"]), -int(item["overlap_count"]), item["left_column"]))
        return _ok({"candidates": candidates[:10]})

    @tool(
        "find_workbook_cells",
        (
            "Find up to sixteen model-supplied labels, period values, or other exact cell contents across "
            "a workbook in one call. Every bounded match is returned, so similar labels such as Revenue and "
            "Total Revenue remain visible instead of being auto-selected. Results never infer a target or write "
            "scope. For truncated results, repeat the same query and filters with its next_offset as offset; "
            "offset applies separately to each query. By default the response also includes compact local facts for the matched cells, avoiding a "
            "second serial inspection call. Supply path "
            "for a public input, or candidate_id and optional artifact_name for an executed candidate."
        ),
        {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "candidate_id": {"type": "string"},
                "artifact_name": {"type": "string"},
                "queries": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 16,
                    "items": {"type": "string"},
                },
                "sheets": {
                    "type": "array",
                    "maxItems": 16,
                    "items": {"type": "string"},
                },
                "match_mode": {
                    "type": "string",
                    "enum": ["exact", "contains"],
                },
                "max_hits_per_query": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 30,
                },
                "offset": {"type": "integer", "minimum": 0},
                "include_formulas": {"type": "boolean"},
                "include_context": {"type": "boolean"},
                "context_radius": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 2,
                },
            },
            "required": ["queries"],
            "additionalProperties": False,
        },
    )
    async def find_workbook_cells(args: dict[str, Any]) -> dict[str, Any]:
        invalid = _validate_args(
            args,
            {
                "path", "candidate_id", "artifact_name", "queries", "sheets",
                "match_mode", "max_hits_per_query", "offset", "include_formulas",
                "include_context", "context_radius",
            },
        )
        if invalid is not None:
            return invalid
        invalid = _validate_text_args(args, optional=("path", "candidate_id", "artifact_name"))
        if invalid is not None:
            return invalid
        if not isinstance(args.get("queries"), list) or any(
            not isinstance(item, str) or not item.strip() for item in args.get("queries") or []
        ):
            return _err(
                "queries must contain only non-empty strings",
                code="invalid_sequence",
                details={"parameter": "queries"},
            )
        if args.get("sheets") is not None and (
            not isinstance(args.get("sheets"), list)
            or any(not isinstance(item, str) or not item.strip() for item in args["sheets"])
        ):
            return _err(
                "sheets must contain only non-empty strings",
                code="invalid_sequence",
                details={"parameter": "sheets"},
            )
        file_path, candidate_id, resolution_error = _inspection_path(args)
        if file_path is None or file_path.suffix.lower() not in WORKBOOK_EVIDENCE_SUFFIXES:
            return _err(
                resolution_error
                or f"not a workbook input: {args.get('path') or candidate_id}"
            )
        queries = args.get("queries")
        if not isinstance(queries, list) or not (1 <= len(queries) <= 16) \
                or any(not isinstance(item, str) or not item.strip() for item in queries):
            return _err("queries must contain between one and sixteen strings")
        sheets = args.get("sheets")
        if sheets is not None and not isinstance(sheets, list):
            return _err("sheets must be an array when supplied")
        if sheets is not None and any(not isinstance(item, str) or not item.strip() for item in sheets):
            return _err("sheets must contain non-empty strings")
        try:
            match_mode = normalize_enum(
                args.get("match_mode") if args.get("match_mode") is not None else "contains",
                "match_mode",
                {"exact", "contains"},
            )
        except WorkbookProtocolError as exc:
            return _err(str(exc), code=exc.code, details=exc.to_dict())
        max_hits, integer_error = _request_int(
            args, "max_hits_per_query", default=12, minimum=1, maximum=30
        )
        if integer_error:
            return _err(integer_error, code="invalid_integer", details={"parameter": "max_hits_per_query"})
        offset, integer_error = _request_int(args, "offset", default=0, minimum=0)
        if integer_error:
            return _err(integer_error, code="invalid_integer", details={"parameter": "offset"})
        include_formulas, bool_error = _request_bool(args, "include_formulas", default=False)
        if bool_error:
            return _err(bool_error, code="invalid_boolean", details={"parameter": "include_formulas"})
        try:
            payload = safe_find_workbook_cells(
                file_path,
                list(queries),
                sheets=list(sheets or []),
                match_mode=match_mode,
                max_hits_per_query=int(max_hits),
                include_formulas=bool(include_formulas),
                offset=int(offset),
            )
        except Exception as exc:
            return _err(
                f"cannot search workbook: {type(exc).__name__}: {exc}",
                code="reader_failure", details={"origin": "harness", "model_actionable": False},
            )
        if candidate_id:
            payload["candidate_id"] = candidate_id
        include_context, bool_error = _request_bool(args, "include_context", default=True)
        if bool_error:
            return _err(bool_error, code="invalid_boolean", details={"parameter": "include_context"})
        if include_context:
            matched_cells: list[dict[str, str]] = []
            seen_cells: set[tuple[str, str]] = set()
            for result in payload.get("results") or []:
                for match in result.get("matches") or []:
                    key = (
                        str(match.get("sheet") or "").casefold(),
                        str(match.get("cell") or "").upper(),
                    )
                    if key in seen_cells:
                        continue
                    seen_cells.add(key)
                    matched_cells.append(
                        {
                            "sheet": str(match.get("sheet") or ""),
                            "cell": str(match.get("cell") or ""),
                        }
                    )
            context_radius, integer_error = _request_int(
                args, "context_radius", default=1, minimum=0, maximum=2
            )
            if integer_error:
                return _err(integer_error, code="invalid_integer", details={"parameter": "context_radius"})
            context_limit = 32
            try:
                context = workbook_evidence_store.inspect_cells(
                    file_path,
                    matched_cells[:context_limit],
                    context_radius=int(context_radius),
                    include_dependencies=False,
                ) if matched_cells else {"cells": []}
                payload["cell_contexts"] = context.get("cells") or []
                payload["cell_contexts_truncated"] = len(matched_cells) > context_limit
            except Exception as exc:
                payload["cell_contexts"] = []
                payload["cell_context_error"] = f"{type(exc).__name__}: {exc}"
        return _ok(payload)

    @tool(
        "inspect_workbook_cells",
        (
            "Inspect up to sixteen exact model-chosen workbook cells in one call. Returns value/formula, "
            "number format and style identity, merged-range membership, bounded local coordinates, nearest "
            "nonempty cells to the left and above, neighboring formula shapes, and optional direct static "
            "references. Set include_reference_facts=true when the calculated/source cells behind those "
            "references are needed; the returned source values and nearby text are bounded facts, not "
            "authoritative headers. These are workbook facts, not target or correctness judgments. "
            "Optionally set fields to project only value, formula, calculation, format, style, context, "
            "dependencies, or reference_facts; omitted fields do not change the underlying workbook facts. "
            "For example, fields=['formula','calculation'] returns the exact expression and available saved "
            "calculation result without the broader neighborhood."
        ),
        {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "candidate_id": {"type": "string"},
                "artifact_name": {"type": "string"},
                "cells": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 16,
                    "items": {
                        "type": "object",
                        "properties": {
                            "sheet": {"type": "string"},
                            "cell": {"type": "string"},
                        },
                        "required": ["sheet", "cell"],
                        "additionalProperties": False,
                    },
                },
                "context_radius": {"type": "integer", "minimum": 0, "maximum": 2},
                "include_dependencies": {"type": "boolean"},
                "include_reference_facts": {"type": "boolean"},
                "fields": {
                    "type": "array",
                    "maxItems": 8,
                    "items": {
                        "type": "string",
                        "enum": sorted(_CELL_OBSERVATION_FIELDS),
                    },
                    "description": (
                        "Optional field groups. Explicit dependencies/reference_facts are unioned with the "
                        "legacy boolean flags; an empty array is invalid."
                    ),
                },
            },
            "required": ["cells"],
            "additionalProperties": False,
        },
    )
    async def inspect_workbook_cells(args: dict[str, Any]) -> dict[str, Any]:
        invalid = _validate_args(
            args,
            {
                "path", "candidate_id", "artifact_name", "cells", "context_radius",
                "include_dependencies", "include_reference_facts", "fields",
            },
        )
        if invalid is not None:
            return invalid
        invalid = _validate_text_args(args, optional=("path", "candidate_id", "artifact_name"))
        if invalid is not None:
            return invalid
        record_error = _validate_object_list(
            args.get("cells"),
            "cells",
            allowed={"sheet", "cell"},
            required={"sheet", "cell"},
            maximum=16,
        )
        if record_error:
            return _err(record_error, code="invalid_record", details={"parameter": "cells"})
        file_path, candidate_id, resolution_error = _inspection_path(args)
        if file_path is None or file_path.suffix.casefold() not in WORKBOOK_EVIDENCE_SUFFIXES:
            return _err(
                resolution_error
                or f"not an OOXML workbook input: {args.get('path') or candidate_id}"
            )
        cells = args.get("cells")
        if not isinstance(cells, list) or not (1 <= len(cells) <= 16):
            return _err("cells must be an array of exact sheet/cell objects")
        for index, item in enumerate(cells):
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("sheet"), str)
                or not item.get("sheet").strip()
                or not isinstance(item.get("cell"), str)
                or not item.get("cell").strip()
            ):
                return _err(
                    f"cells[{index}] must contain non-empty sheet and cell strings",
                    code="invalid_cell_request",
                    details={"index": index},
                )
        fields, fields_error = _normalize_observation_fields(
            args.get("fields") if "fields" in args else None,
        )
        if fields_error:
            return _err(fields_error)
        include_dependencies, bool_error = _request_bool(
            args, "include_dependencies", default=False
        )
        if bool_error:
            return _err(bool_error, code="invalid_boolean", details={"parameter": "include_dependencies"})
        include_reference_facts, bool_error = _request_bool(
            args, "include_reference_facts", default=False
        )
        if bool_error:
            return _err(bool_error, code="invalid_boolean", details={"parameter": "include_reference_facts"})
        context_radius, integer_error = _request_int(
            args, "context_radius", default=1, minimum=0, maximum=2
        )
        if integer_error:
            return _err(integer_error, code="invalid_integer", details={"parameter": "context_radius"})
        include_dependencies = bool(include_dependencies) or (
            fields is not None and "dependencies" in fields
        )
        include_reference_facts = bool(include_reference_facts) or (
            fields is not None and "reference_facts" in fields
        )
        if fields is not None:
            if include_dependencies and "dependencies" not in fields:
                fields.append("dependencies")
            if include_reference_facts and "reference_facts" not in fields:
                fields.append("reference_facts")
        try:
            shared = _read_cell_facts_shared(
                workbook_evidence_store,
                file_path,
                cells,
                context_radius=int(context_radius),
                include_dependencies=include_dependencies,
                include_reference_facts=include_reference_facts,
            )
        except Exception as exc:
            return _err(f"cannot inspect workbook cells: {type(exc).__name__}: {exc}",
                        code="reader_failure", details={"origin": "harness", "model_actionable": False})
        if not shared.get("ok"):
            info = shared.get("error_info") or {}
            return _err(str(shared.get("error") or "cannot inspect workbook cells"),
                        code=info.get("code", "reader_failure"),
                        details={key: value for key, value in info.items() if key not in {"message", "code"}})
        payload = dict(shared.get("facts") or {})
        payload = _project_cell_observation_payload(payload, fields)
        if candidate_id:
            payload["candidate_id"] = candidate_id
        return _ok(payload)

    @tool(
        "trace_workbook_dependencies",
        (
            "Trace static Excel precedents and/or dependents from up to sixteen exact cells. The bounded result "
            "reports formulas, constants, edges, cycles, unresolved syntax, and truncation explicitly. It does "
            "not calculate formulas or claim that a business result is correct."
        ),
        {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "candidate_id": {"type": "string"},
                "artifact_name": {"type": "string"},
                "cells": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 16,
                    "items": {
                        "type": "object",
                        "properties": {
                            "sheet": {"type": "string"},
                            "cell": {"type": "string"},
                        },
                        "required": ["sheet", "cell"],
                        "additionalProperties": False,
                    },
                },
                "direction": {
                    "type": "string",
                    "enum": ["precedents", "dependents", "both"],
                },
                "max_depth": {"type": "integer", "minimum": 0, "maximum": 12},
                "max_nodes": {"type": "integer", "minimum": 1, "maximum": 120},
            },
            "required": ["cells"],
            "additionalProperties": False,
        },
    )
    async def trace_workbook_dependencies(args: dict[str, Any]) -> dict[str, Any]:
        invalid = _validate_args(
            args,
            {"path", "candidate_id", "artifact_name", "cells", "direction", "max_depth", "max_nodes"},
        )
        if invalid is not None:
            return invalid
        invalid = _validate_text_args(args, optional=("path", "candidate_id", "artifact_name"))
        if invalid is not None:
            return invalid
        record_error = _validate_object_list(
            args.get("cells"),
            "cells",
            allowed={"sheet", "cell"},
            required={"sheet", "cell"},
            maximum=16,
        )
        if record_error:
            return _err(record_error, code="invalid_record", details={"parameter": "cells"})
        file_path, candidate_id, resolution_error = _inspection_path(args)
        if file_path is None or file_path.suffix.casefold() not in WORKBOOK_EVIDENCE_SUFFIXES:
            return _err(
                resolution_error
                or f"not an OOXML workbook input: {args.get('path') or candidate_id}"
            )
        cells = args.get("cells")
        if not isinstance(cells, list) or not (1 <= len(cells) <= 16):
            return _err("cells must be an array of exact sheet/cell objects")
        for index, item in enumerate(cells):
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("sheet"), str)
                or not item.get("sheet").strip()
                or not isinstance(item.get("cell"), str)
                or not item.get("cell").strip()
            ):
                return _err(
                    f"cells[{index}] must contain non-empty sheet and cell strings",
                    code="invalid_cell_request",
                    details={"index": index},
                )
        direction_value = args.get("direction") if args.get("direction") is not None else "both"
        try:
            direction = normalize_enum(
                direction_value,
                "direction",
                {"precedents", "dependents", "both"},
            )
        except WorkbookProtocolError as exc:
            return _err(str(exc), code=exc.code, details=exc.to_dict())
        max_depth, integer_error = _request_int(
            args, "max_depth", default=3, minimum=0, maximum=12
        )
        if integer_error:
            return _err(integer_error, code="invalid_integer", details={"parameter": "max_depth"})
        max_nodes, integer_error = _request_int(
            args, "max_nodes", default=80, minimum=1, maximum=120
        )
        if integer_error:
            return _err(integer_error, code="invalid_integer", details={"parameter": "max_nodes"})
        try:
            payload = workbook_evidence_store.trace_dependencies(
                file_path,
                cells,
                direction=direction,
                max_depth=int(max_depth),
                max_nodes=int(max_nodes),
            )
        except Exception as exc:
            return _err(
                f"cannot trace workbook dependencies: {type(exc).__name__}: {exc}",
                code="reader_failure", details={"origin": "harness", "model_actionable": False},
            )
        if candidate_id:
            payload["candidate_id"] = candidate_id
        return _ok(payload)

    @tool(
        "inspect_workbook_objects",
        (
            "Read bounded factual state for workbook objects without changing the file. Use kind=directory "
            "for a shallow index, then query an exact object id or exact object name with kind=filter, chart, pivot, "
            "conditional_formatting, table, validation, layout, sheet, workbook, or name. Results are "
            "version-bound to the supplied input/candidate and paginated; unsupported fields and object "
            "details are labelled unknown rather than guessed. This is observation, not a target or "
            "business-correctness judgment."
        ),
        {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "candidate_id": {"type": "string"},
                "artifact_name": {"type": "string"},
                "kind": {
                    "type": "string",
                    "enum": [
                        "directory", "workbook", "sheet", "layout", "filter", "chart",
                        "pivot", "conditional_formatting", "table", "validation", "name",
                    ],
                },
                "sheet": {"type": "string"},
                "object_id": {"type": "string"},
                "object_name": {"type": "string"},
                "fields": {
                    "type": "array",
                    "maxItems": 50,
                    "items": {"type": "string"},
                },
                "offset": {"type": "integer", "minimum": 0},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                "property_offset": {"type": "integer", "minimum": 0},
                "property_limit": {"type": "integer", "minimum": 1, "maximum": 100},
            },
            "additionalProperties": False,
        },
    )
    async def inspect_workbook_objects(args: dict[str, Any]) -> dict[str, Any]:
        invalid = _validate_args(
            args,
            {
                "path", "candidate_id", "artifact_name", "kind", "sheet", "object_id", "object_name",
                "fields", "offset", "limit", "property_offset", "property_limit",
            },
        )
        if invalid is not None:
            return invalid
        invalid = _validate_text_args(args, optional=("path", "candidate_id", "artifact_name", "sheet", "object_id", "object_name"))
        if invalid is not None:
            return invalid
        if args.get("fields") is not None and (
            not isinstance(args.get("fields"), list)
            or any(not isinstance(field, str) or not field.strip() for field in args["fields"])
        ):
            return _err(
                "fields must contain only non-empty strings",
                code="invalid_sequence",
                details={"parameter": "fields"},
            )
        file_path, candidate_id, resolution_error = _inspection_path(args)
        if file_path is None or file_path.suffix.casefold() not in WORKBOOK_EVIDENCE_SUFFIXES:
            return _err(
                resolution_error
                or f"not an OOXML workbook input: {args.get('path') or candidate_id}"
            )
        kind_value = args.get("kind") if args.get("kind") is not None else "directory"
        supported_kinds = {
            "directory", "workbook", "sheet", "layout", "filter", "chart",
            "pivot", "conditional_formatting", "table", "validation", "name",
        }
        try:
            kind = normalize_enum(kind_value, "kind", supported_kinds)
        except WorkbookProtocolError as exc:
            return _err(str(exc), code=exc.code, details=exc.to_dict())
        offset, integer_error = _request_int(args, "offset", default=0, minimum=0)
        if integer_error:
            return _err(integer_error, code="invalid_integer", details={"parameter": "offset"})
        limit, integer_error = _request_int(args, "limit", default=20, minimum=1, maximum=50)
        if integer_error:
            return _err(integer_error, code="invalid_integer", details={"parameter": "limit"})
        property_offset, integer_error = _request_int(
            args, "property_offset", default=0, minimum=0
        )
        if integer_error:
            return _err(integer_error, code="invalid_integer", details={"parameter": "property_offset"})
        property_limit, integer_error = _request_int(
            args, "property_limit", default=20, minimum=1, maximum=100
        )
        if integer_error:
            return _err(integer_error, code="invalid_integer", details={"parameter": "property_limit"})
        for name in ("sheet", "object_id", "object_name"):
            if args.get(name) is not None and not isinstance(args.get(name), str):
                return _err(f"{name} must be a string", code="invalid_type", details={"parameter": name})
        fields = args.get("fields")
        if fields is not None and (
            not isinstance(fields, list)
            or len(fields) > 50
            or any(not isinstance(field, str) or not field.strip() for field in fields)
        ):
            return _err(
                "fields must be an array of at most 50 non-empty strings",
                code="invalid_sequence",
                details={"parameter": "fields"},
            )
        try:
            payload = workbook_evidence_store.inspect_objects(
                file_path,
                kind=kind,
                sheet=str(args.get("sheet") or ""),
                object_id=str(args.get("object_id") or ""),
                object_name=str(args.get("object_name") or ""),
                fields=fields if fields is not None else (),
                offset=int(offset),
                limit=int(limit),
                property_offset=int(property_offset),
                property_limit=int(property_limit),
                version_bound_to=candidate_id or "input",
            )
        except Exception as exc:
            return _err(
                f"cannot inspect workbook objects: {type(exc).__name__}: {exc}",
                code="reader_failure", details={"origin": "harness", "model_actionable": False},
            )
        if candidate_id:
            payload["candidate_id"] = candidate_id
        return _ok(payload)

    @tool(
        "inspect_workbook",
        (
            "Inspect every workbook sheet through one compact objective inventory: exact sheet name, shape, "
            "used range, and formula count. Supply path for a public input, or candidate_id and optional "
            "artifact_name for an executed candidate. Inspect an exact sheet or range for cell-level evidence."
        ),
        {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "candidate_id": {"type": "string"},
                "artifact_name": {"type": "string"},
            },
            "additionalProperties": False,
        },
    )
    async def inspect_workbook(args: dict[str, Any]) -> dict[str, Any]:
        invalid = _validate_args(args, {"path", "candidate_id", "artifact_name"})
        if invalid is not None:
            return invalid
        invalid = _validate_text_args(args, optional=("path", "candidate_id", "artifact_name"))
        if invalid is not None:
            return invalid
        file_path, candidate_id, resolution_error = _inspection_path(args)
        if file_path is None or file_path.suffix.lower() not in {".xlsx", ".xlsm", ".xls"}:
            return _err(
                resolution_error
                or f"not a workbook input: {args.get('path') or candidate_id}"
            )
        try:
            summary = safe_workbook_summary(
                file_path,
                sheet_role_resolver=(
                    (lambda sheet_name: _unrestricted_product_sheet_role(sheet_name))
                    if candidate_id
                    else (lambda sheet_name: _sheet_role(file_path, sheet_name))
                ),
                evidence_store=workbook_evidence_store,
            )
        except Exception as exc:
            return _err(
                f"cannot inspect workbook: {type(exc).__name__}: {exc}",
                code="reader_failure", details={"origin": "harness", "model_actionable": False},
            )
        if candidate_id:
            summary["candidate_id"] = candidate_id
        return _ok(summary)

    @tool(
        "inspect_sheet",
        (
            "Inspect an explicit workbook-sheet page. Small sheets can be returned in one call; large "
            "sheets include the exact returned A1 range and continuation offsets instead of silently "
            "clamping the request. start_row and start_col are 1-based. A complete small page automatically "
            "includes coordinate axes plus sparse nonblank, formula, and styled-cell facts, including "
            "styled blanks. For a partial or large "
            "page set include_cell_facts=true when those facts are needed. Supply fields to retain selected "
            "cell-fact groups without changing the page bounds. Supply path for a public input, or candidate_id and optional "
            "artifact_name for an executed candidate."
        ),
        {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "candidate_id": {"type": "string"},
                "artifact_name": {"type": "string"},
                "sheet": {"type": "string"},
                "rows": {"type": "integer", "minimum": 1},
                "cols": {"type": "integer", "minimum": 1},
                "start_row": {"type": "integer", "minimum": 1},
                "start_col": {"type": "integer", "minimum": 1},
                "include_cell_facts": {"type": "boolean"},
                "fields": {
                    "type": "array",
                    "maxItems": 8,
                    "items": {
                        "type": "string",
                        "enum": sorted(_CELL_OBSERVATION_FIELDS),
                    },
                    "description": (
                        "Optional cell-fact groups. Explicit fields retain coordinate facts; "
                        "context/dependencies/reference_facts are labelled unavailable here and "
                        "should be requested with cells/ranges/dependencies."
                    ),
                },
            },
            "required": ["sheet"],
            "additionalProperties": False,
        },
    )
    async def inspect_sheet(args: dict[str, Any]) -> dict[str, Any]:
        invalid = _validate_args(
            args,
            {
                "path", "candidate_id", "artifact_name", "sheet", "rows", "cols",
                "start_row", "start_col", "include_cell_facts", "fields",
            },
        )
        if invalid is not None:
            return invalid
        invalid = _validate_text_args(args, required=("sheet",), optional=("path", "candidate_id", "artifact_name"))
        if invalid is not None:
            return invalid
        file_path, candidate_id, resolution_error = _inspection_path(args)
        if file_path is None:
            return _err(
                resolution_error
                or f"missing workbook input: {args.get('path') or candidate_id}"
            )
        sheet_name = str(args.get("sheet") or "")
        parsed: dict[str, int] = {}
        for name, default in (("rows", 8), ("cols", 12), ("start_row", 1), ("start_col", 1)):
            parsed[name], integer_error = _request_int(args, name, default=default, minimum=1)
            if integer_error:
                return _err(integer_error, code="invalid_integer", details={"parameter": name})
        include_cell_facts, bool_error = _request_bool(
            args, "include_cell_facts", default=False
        )
        if bool_error:
            return _err(bool_error, code="invalid_boolean", details={"parameter": "include_cell_facts"})
        fields, fields_error = _normalize_observation_fields(
            args.get("fields") if "fields" in args else None,
        )
        if fields_error:
            return _err(
                fields_error,
                code="invalid_fields",
                details={"parameter": "fields"},
            )
        if fields is not None:
            # A projection is a request for facts, not a request to change the
            # page bounds.  The reader still applies its ordinary cell budget.
            include_cell_facts = True
        explicit_geometry = any(
            key in args for key in ("rows", "cols", "start_row", "start_col")
        )
        observation_key = (
            candidate_id or "input",
            str(file_path),
            sheet_name,
        )
        auto_complete_small = (
            observation_key not in inspected_workbook_sheets
            and not explicit_geometry
        )
        try:
            raw_preview = safe_workbook_sheet_preview(
                file_path,
                sheet_name,
                rows=int(parsed["rows"]),
                cols=int(parsed["cols"]),
                start_row=int(parsed["start_row"]),
                start_col=int(parsed["start_col"]),
                sheet_role=(
                    _unrestricted_product_sheet_role(sheet_name)
                    if candidate_id
                    else _sheet_role(file_path, sheet_name)
                ),
                include_cell_facts=(include_cell_facts if "include_cell_facts" in args or fields is not None else None),
                evidence_store=workbook_evidence_store,
                geometry_cell_budget=(
                    _MAX_RANGE_BATCH_CELLS
                    if explicit_geometry or auto_complete_small
                    else None
                ),
                exact_requested_rectangle=explicit_geometry,
                auto_complete_small=auto_complete_small,
            )
            total_rows = int(raw_preview.get("max_row") or 0)
            total_cols = int(raw_preview.get("max_column") or 0)
            complete_small_candidate = bool(
                auto_complete_small
                and 0 < total_rows * total_cols <= _MAX_RANGE_BATCH_CELLS
                and int(raw_preview.get("window", {}).get("returned_cell_count") or 0)
                    == total_rows * total_cols
            )
            preview = _project_sheet_preview(deepcopy(raw_preview), fields)
            if complete_small_candidate:
                full_bytes = len(
                    json.dumps(preview, ensure_ascii=False, default=str).encode("utf-8")
                )
                if full_bytes > _DEFAULT_WHOLE_SHEET_BYTES:
                    preview = _project_sheet_preview(
                        _crop_sheet_preview_page(raw_preview), fields
                    )
        except KeyError:
            return _err(f"missing sheet: {sheet_name}")
        except Exception as exc:
            return _err(
                f"cannot inspect sheet: {type(exc).__name__}: {exc}",
                code="reader_failure", details={"origin": "harness", "model_actionable": False},
            )
        inspected_workbook_sheets.add(observation_key)
        if candidate_id:
            preview["candidate_id"] = candidate_id
        if candidate_probe_session is not None:
            range_record = candidate_probe_session.record_sheet_inspection(
                workbook=file_path.name,
                sheet=sheet_name,
                returned_range=str(preview.get("returned_range") or ""),
                candidate_id=candidate_id,
            )
            if range_record is not None:
                preview["range_handle"] = str(range_record.get("range_handle") or "")
                preview["workbook_version"] = str(
                    range_record.get("workbook_version") or "input"
                )
        return _ok(preview)

    @tool(
        "inspect_ranges",
        (
            "Inspect up to eight model-chosen workbook ranges in one call under a shared cell budget. "
            "Use this when the relevant independent ranges are already known; it does not choose targets "
            "or infer task meaning. Each result reports its exact returned range and whether the requested "
            "range was complete. Formula and styled-cell facts are included by default. Supply path for a "
            "public input, or candidate_id and optional artifact_name for an executed candidate. An optional "
            "top-level fields array applies to every range; a per-range fields array keeps only the selected "
            "value/formula/calculation/format/style/context/"
            "dependency/reference groups while retaining exact cell coordinates."
        ),
        {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "candidate_id": {"type": "string"},
                "artifact_name": {"type": "string"},
                "ranges": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": _MAX_RANGE_BATCH_ITEMS,
                    "items": {
                        "type": "object",
                        "properties": {
                            "sheet": {"type": "string"},
                            "range": {"type": "string"},
                            "include_cell_facts": {"type": "boolean"},
                            "fields": {
                                "type": "array",
                                "maxItems": 8,
                                "items": {
                                    "type": "string",
                                    "enum": sorted(_CELL_OBSERVATION_FIELDS),
                                },
                            },
                        },
                        "required": ["sheet", "range"],
                        "additionalProperties": False,
                    },
                },
                "fields": {
                    "type": "array",
                    "maxItems": 8,
                    "items": {
                        "type": "string",
                        "enum": sorted(_CELL_OBSERVATION_FIELDS),
                    },
                    "description": (
                        "Optional field groups applied to every range; a per-range fields value "
                        "must agree with it when both are supplied."
                    ),
                },
            },
            "required": ["ranges"],
            "additionalProperties": False,
        },
    )
    async def inspect_ranges(args: dict[str, Any]) -> dict[str, Any]:
        invalid = _validate_args(
            args,
            {"path", "candidate_id", "artifact_name", "ranges", "fields"},
        )
        if invalid is not None:
            return invalid
        invalid = _validate_text_args(args, optional=("path", "candidate_id", "artifact_name"))
        if invalid is not None:
            return invalid
        record_error = _validate_object_list(
            args.get("ranges"),
            "ranges",
            allowed={"sheet", "range", "include_cell_facts", "fields"},
            required={"sheet", "range"},
            maximum=_MAX_RANGE_BATCH_ITEMS,
        )
        if record_error:
            return _err(record_error, code="invalid_record", details={"parameter": "ranges"})
        file_path, candidate_id, resolution_error = _inspection_path(args)
        if file_path is None:
            return _err(
                resolution_error
                or f"missing workbook input: {args.get('path') or candidate_id}"
            )
        range_requests = args.get("ranges")
        if not isinstance(range_requests, list):
            return _err("ranges must be an array")
        batch_fields, fields_error = _normalize_observation_fields(
            args.get("fields") if "fields" in args else None,
        )
        if fields_error:
            return _err(
                fields_error,
                code="invalid_fields",
                details={"parameter": "fields"},
            )
        normalized_ranges: list[dict[str, Any]] = []
        range_fields: list[list[str] | None] = []
        for index, raw_request in enumerate(range_requests):
            if not isinstance(raw_request, dict):
                return _err(f"range request {index} must be an object")
            for name in ("sheet", "range"):
                if not isinstance(raw_request.get(name), str) or not raw_request.get(name).strip():
                    return _err(
                        f"range request {index}.{name} must be a non-empty string",
                        code="invalid_type",
                        details={"parameter": f"ranges[{index}].{name}"},
                    )
            if "include_cell_facts" in raw_request and type(raw_request["include_cell_facts"]) is not bool:
                return _err(
                    f"range request {index}.include_cell_facts must be a JSON boolean",
                    code="invalid_boolean",
                    details={"parameter": f"ranges[{index}].include_cell_facts"},
                )
            fields, fields_error = _normalize_observation_fields(
                raw_request.get("fields") if "fields" in raw_request else None,
            )
            if fields_error:
                return _err(f"range request {index}: {fields_error}")
            if batch_fields is not None and fields is not None and fields != batch_fields:
                return _err(
                    f"range request {index}.fields conflicts with top-level fields",
                    code="conflicting_fields",
                    details={"parameter": f"ranges[{index}].fields"},
                )
            if fields is None and batch_fields is not None:
                fields = list(batch_fields)
            request = dict(raw_request)
            if fields is not None:
                # Selection requires cell facts; retain an explicitly false
                # legacy flag as a clear unavailable result rather than
                # silently returning a matrix with no requested facts.
                if "include_cell_facts" not in request:
                    request["include_cell_facts"] = True
                request["fields"] = fields
            normalized_ranges.append(request)
            range_fields.append(fields)
        try:
            payload = safe_workbook_ranges_preview(
                file_path,
                normalized_ranges,
                sheet_role_resolver=(
                    (lambda sheet_name: _unrestricted_product_sheet_role(sheet_name))
                    if candidate_id
                    else (lambda sheet_name: _sheet_role(file_path, sheet_name))
                ),
                evidence_store=workbook_evidence_store,
            )
            for index, preview in enumerate(payload.get("ranges") or []):
                if isinstance(preview, dict):
                    fields = range_fields[index] if index < len(range_fields) else None
                    _project_range_preview(preview, fields)
                    # The explicit projection is itself the requested compact
                    # fact view.  Keep those selected cell facts addressable;
                    # the legacy no-fields path retains its existing matrix /
                    # cell-run encoding unchanged.
                    if fields is None:
                        _compact_workbook_preview_for_model(preview)
        except KeyError as exc:
            return _err(f"missing sheet: {exc.args[0]}")
        except Exception as exc:
            return _err(
                f"cannot inspect ranges: {type(exc).__name__}: {exc}",
                code="reader_failure", details={"origin": "harness", "model_actionable": False},
            )
        if candidate_id:
            payload["candidate_id"] = candidate_id
        for preview in payload.get("ranges") or []:
            sheet_name = str(preview.get("sheet") or "")
            if not candidate_id:
                inspected_workbook_sheets.add(
                    ("input", str(file_path), sheet_name)
                )
            if candidate_probe_session is not None:
                range_record = candidate_probe_session.record_sheet_inspection(
                    workbook=file_path.name,
                    sheet=sheet_name,
                    returned_range=str(preview.get("returned_range") or ""),
                    candidate_id=candidate_id,
                )
                if range_record is not None:
                    preview["range_handle"] = str(
                        range_record.get("range_handle") or ""
                    )
                    preview["workbook_version"] = str(
                        range_record.get("workbook_version") or "input"
                    )
        return _ok(payload)

    @tool(
        "formula_cells",
        (
            "List a bounded page of formula-bearing cells from a workbook sheet. "
            "Use next_start_row and next_start_col to continue when truncated. Supply path for a public "
            "input, or candidate_id and optional artifact_name for an executed candidate."
        ),
        {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "candidate_id": {"type": "string"},
                "artifact_name": {"type": "string"},
                "sheet": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200},
                "start_row": {"type": "integer", "minimum": 1},
                "start_col": {"type": "integer", "minimum": 1},
            },
            "required": ["sheet"],
            "additionalProperties": False,
        },
    )
    async def formula_cells(args: dict[str, Any]) -> dict[str, Any]:
        invalid = _validate_args(
            args,
            {"path", "candidate_id", "artifact_name", "sheet", "limit", "start_row", "start_col"},
        )
        if invalid is not None:
            return invalid
        invalid = _validate_text_args(args, required=("sheet",), optional=("path", "candidate_id", "artifact_name"))
        if invalid is not None:
            return invalid
        file_path, candidate_id, resolution_error = _inspection_path(args)
        if file_path is None:
            return _err(
                resolution_error
                or f"missing workbook input: {args.get('path') or candidate_id}"
            )
        sheet_name = str(args.get("sheet") or "")
        limit, integer_error = _request_int(args, "limit", default=40, minimum=1, maximum=200)
        if integer_error:
            return _err(integer_error, code="invalid_integer", details={"parameter": "limit"})
        start_row, integer_error = _request_int(args, "start_row", default=1, minimum=1)
        if integer_error:
            return _err(integer_error, code="invalid_integer", details={"parameter": "start_row"})
        start_col, integer_error = _request_int(args, "start_col", default=1, minimum=1)
        if integer_error:
            return _err(integer_error, code="invalid_integer", details={"parameter": "start_col"})
        role = (
            _unrestricted_product_sheet_role(sheet_name)
            if candidate_id
            else _sheet_role(file_path, sheet_name)
        )
        try:
            payload = safe_workbook_formula_cells(
                file_path,
                sheet_name,
                limit=int(limit),
                start_row=int(start_row),
                start_col=int(start_col),
                sheet_role=role,
            )
        except KeyError:
            return _err(f"missing sheet: {sheet_name}")
        except Exception as exc:
            return _err(
                f"cannot list formulas: {type(exc).__name__}: {exc}",
                code="reader_failure", details={"origin": "harness", "model_actionable": False},
            )
        if candidate_id:
            payload["candidate_id"] = candidate_id
        return _ok(payload)

    @tool(
        "read_observation",
        "Continue a saved result without rereading or executing. Pass returned cursor alone for the next page. To select a different section use observation_id + pointer, starting at offset 0; section offsets and whole-result offsets differ. Records retain exact values and candidate identity. In request-first pages, a block's cell_fact_defaults applies only to that block's cell facts unless a cell explicitly provides the field. Differing outer context is preserved as observation_<key>. delivery_complete refers to this selected section, not task correctness.",
        {"type": "object", "properties": {
            "cursor": {"type": "string", "description": "Copy from continuation; use alone."},
            "observation_id": {"type": "string"},
            "pointer": {"type": "string"},
            "offset": {"type": "integer", "minimum": 0},
        }, "additionalProperties": False},
    )
    async def read_observation(args: dict[str, Any]) -> dict[str, Any]:
        invalid = _validate_args(args, {"cursor", "observation_id", "pointer", "offset"})
        if invalid is not None:
            return invalid
        try:
            if "cursor" in args:
                decoded = root_continuation_arguments(args["cursor"])
                # Redundant selectors cannot change cursor identity or scope.
                # Empty/zero values may be optional-argument placeholders.
                redundant = {key: value for key, value in args.items() if key != "cursor"}
                if (any(key not in {"observation_id", "pointer", "offset"} for key in redundant)
                        or ("observation_id" in redundant and redundant["observation_id"] not in ("", decoded["observation_id"]))
                        or ("pointer" in redundant and redundant["pointer"] != "")
                        or ("offset" in redundant and (type(redundant["offset"]) is not int
                            or redundant["offset"] not in (0, decoded["offset"])))):
                    raise ValueError("use cursor alone; do not mix it with observation_id, pointer or offset")
                args = decoded
            page = observation_transport.read(
                args.get("observation_id"), pointer=args.get("pointer", ""), offset=args.get("offset", 0),
            )
            # The page is already budgeted in this encoding. Do not put a
            # page through _ok again and create a snapshot of the page itself.
            return {"content": [{"type": "text", "text": json.dumps(
                page, ensure_ascii=False, allow_nan=False, separators=(",", ":"),
            )}]}
        except (ValueError, OSError) as exc:
            return _err(str(exc), code="observation_read_failed", details={"phase": "observation_delivery", "execution_repeated": False})

    reader_tools = {
        definition.name: definition for definition in (
            list_input_files, describe_tabular_input, preview_rows, column_stats, value_counts,
            infer_join_keys, inspect_workbook, inspect_workbook_objects, find_workbook_cells,
            inspect_workbook_cells, inspect_sheet, inspect_ranges, formula_cells, trace_workbook_dependencies,
        )
    }

    async def _inspection_requests_impl(requests, target):
        if isinstance(requests, dict):
            requests = [requests]
        if not isinstance(requests, list) or not 1 <= len(requests) <= 8:
            return [{"status": "invalid_request", "reason": "requests must contain 1..8 query objects"}]
        results = []
        for index, raw in enumerate(requests):
            result = {"request_index": index, "kind": raw.get("kind") if isinstance(raw, dict) else None,
                      **target}
            payloads = []
            validating_request = True
            try:
                name, calls = query_arguments(raw, target, candidate_python_hint=candidate_python_hint)
                validating_request = False
                errors = []
                successful = 0
                for call_index, arguments in enumerate(calls):
                    # Reuse the same validator, scope checks and evidence reader;
                    # this is a local handler call, never a second model request.
                    token = raw_reader_response.set(True)
                    try:
                        response = await reader_tools[name].handler(arguments)
                    finally:
                        raw_reader_response.reset(token)
                    response_status, payload = _decode_reader_response(response)
                    payloads.append(payload)
                    if response_status == "error":
                        error = payload.get("error") if isinstance(payload, dict) else None
                        if not isinstance(error, dict):
                            error = {
                                "code": "reader_error",
                                "message": "reader returned an error",
                                "details": {},
                            }
                        errors.append({
                            "call_index": call_index,
                            "code": str(error.get("code") or "reader_error"),
                            "message": str(error.get("message") or "reader returned an error"),
                            "details": error.get("details") if isinstance(error.get("details"), dict) else {},
                        })
                    else:
                        successful += 1
                result['results'] = payloads
                if errors:
                    result["errors"] = errors
                    result["status"] = "partial" if successful else "error"
                else:
                    # ``returned`` is intentionally not a completeness claim;
                    # each reader payload carries its own read/truncation facts.
                    result['status'] = 'returned'
                coordinate_complete = (
                    not errors
                    and all(_payload_coordinate_complete(payload) for payload in payloads)
                )
                fields_complete = (
                    not errors
                    and all(_payload_fields_complete(payload) for payload in payloads)
                )
                explicit_complete = (
                    not errors
                    and all(
                        not (
                            isinstance(payload, dict)
                            and payload.get("read_complete") is False
                        )
                        for payload in payloads
                    )
                )
                result["coordinate_read_complete"] = coordinate_complete
                result["fields_complete"] = fields_complete
                result["read_complete"] = (
                    coordinate_complete and fields_complete and explicit_complete
                )
                if not errors and not result["read_complete"]:
                    result["status"] = "partial"
                    if not coordinate_complete:
                        result["reason"] = "one or more requested coordinates require continuation"
                    elif not fields_complete:
                        result["reason"] = "one or more requested fields are unavailable"
                    else:
                        result["reason"] = "reader marked the requested read incomplete"
            except ReaderResponseProtocolError as exc:
                # Preserve any chunks decoded before the protocol fault.  A
                # malformed normal response is a reader/transport defect, not
                # a bad model query and must not trigger answer revision.
                if payloads:
                    result["results"] = payloads
                    result["status"] = "partial"
                else:
                    result["status"] = "protocol_error"
                result["error"] = {
                    "code": "reader_response_protocol",
                    "message": str(exc),
                    "details": {"execution_repeated": False, "origin": "harness", "model_actionable": False},
                }
                result["coordinate_read_complete"] = False
                result["fields_complete"] = False
                result["read_complete"] = False
            except (ValueError, TypeError, KeyError) as exc:
                message = str(exc)
                classified = exc.to_dict() if isinstance(exc, WorkbookProtocolError) else None
                # Validation owns caller errors. The same Python exception from
                # a reader implementation must not tell the model to alter its
                # valid query. Declared workbook errors retain their own origin.
                code = classified["code"] if classified else ("invalid_request" if validating_request else "reader_failure")
                details = classified or (_request_error_details(exc) if validating_request else {
                    "execution_repeated": False, "origin": "harness", "model_actionable": False})
                if payloads:
                    result['results'] = payloads
                result.update(
                    status=('partial' if payloads else 'unavailable') if (
                        not validating_request and not classified
                        or classified and (classified.get("phase") in {"read", "identity"}
                            or not classified.get("model_actionable", True))) else 'invalid_request',
                    reason=message,
                    error={
                        "code": code,
                        "message": message,
                        "details": details,
                    },
                    coordinate_read_complete=False,
                    fields_complete=False,
                    read_complete=False,
                )
            except Exception as exc:
                message = f'Read failed: {type(exc).__name__}: {exc}'
                if payloads:
                    result['results'] = payloads
                result.update(
                    status='partial' if payloads else 'unavailable',
                    reason=message,
                    error={
                        "code": "reader_unavailable",
                        "message": message,
                        "details": {"execution_repeated": False, "origin": "harness", "model_actionable": False},
                    },
                    coordinate_read_complete=False,
                    fields_complete=False,
                    read_complete=False,
                )
            results.append(result)
        return results

    async def _inspection_requests(requests, target):
        """Pin every nested reader in one inspect/observe call to one version."""

        if isinstance(requests, str):
            # Some providers serialize an optional nested query as JSON text.
            # Decode exactly one object/array; never guess a request, strip a
            # fence, recursively decode, or let duplicate target keys win.
            def pairs(items):
                result = {}
                for key, value in items:
                    if key in result:
                        raise ValueError("duplicate query key")
                    result[key] = value
                return result

            def non_finite(value):
                raise ValueError("non-finite query constant")

            try:
                requests = json.loads(requests, object_pairs_hook=pairs, parse_constant=non_finite)
                if not isinstance(requests, (dict, list)):
                    raise ValueError("JSON query must be one object or an array of objects")
            except (ValueError, RecursionError) as exc:
                message = f"Invalid JSON query container: {exc}"
                return [{
                    **(target if isinstance(target, dict) else {}),
                    "status": "invalid_request", "reason": message,
                    "error": {"code": "invalid_request", "message": message,
                              "details": {"phase": "observation", "execution_repeated": False}},
                    "coordinate_read_complete": False, "fields_complete": False,
                    "read_complete": False,
                }]

        scope = _ACTIVE_WORKBOOK_READ_SCOPE.get()
        owns_scope = scope is None
        token = _ACTIVE_WORKBOOK_READ_SCOPE.set(_WorkbookReadVersionScope()) if owns_scope else None
        if owns_scope:
            scope = _ACTIVE_WORKBOOK_READ_SCOPE.get()
        try:
            results = await _inspection_requests_impl(requests, target)
            if owns_scope:
                try:
                    scope.verify()
                except RuntimeError:
                    # A response composed while the input path changed is not
                    # a coherent snapshot. Do not expose facts from either
                    # version; the caller can repeat the same observation.
                    safe_results = []
                    for index, raw in enumerate(
                        requests if isinstance(requests, list) else [requests]
                    ):
                        safe_results.append({
                            "request_index": index,
                            "kind": raw.get("kind") if isinstance(raw, dict) else None,
                            **(target if isinstance(target, dict) else {}),
                            "status": "unavailable",
                            "reason": "Workbook changed while the observation was being read; no mixed-version facts were returned.",
                            "error": {
                                "code": "workbook_version_changed",
                                "message": "Workbook changed during observation",
                                "details": {"execution_repeated": False},
                            },
                            "coordinate_read_complete": False,
                            "fields_complete": False,
                            "read_complete": False,
                        })
                    results = safe_results
            return results
        finally:
            if owns_scope and token is not None:
                _ACTIVE_WORKBOOK_READ_SCOPE.reset(token)

    @tool('inspect_table', (
        "Optional precise facts: typed values, formula/cache states, formats and objects; dependencies on request; no Excel. "
        "Ordinary rows/search/computation: run_python(code=...). No need to use both readers. "
        "path selects input; candidate_id selects output; plain path with candidate_id aliases its artifact_name. "
        "Batch up to 8 requests. Example: {kind:'ranges',sheet:'S',ranges:['A1:C8'],fields:['value','formula']}. "
        "Omitted fields for cells/ranges/sheet return value+formula and necessary status; add format/style explicitly. "
        "More arguments: processing_help(topic='query',name=kind). Reply documents encoding and continuation."
    ), INSPECTION_SCHEMA)
    async def inspect_table(args):
        invalid = _validate_args(args, TARGET_KEYS | {'requests'})
        if invalid is not None:
            return invalid
        target = {k: v for k, v in args.items() if k in TARGET_KEYS and v not in (None, '')}
        return _ok({'observations': await _inspection_requests(args.get('requests'), target)})

    @tool('processing_help',
          'Read exact query/native API contracts without Excel or execution. '
          'Use topic=query,name=search or topic=native,name=chart; omit name for a directory. '
          'Help changes no state.',
          {'type': 'object', 'properties': {'topic': {'type':'string','enum':['query','native']},
            'name': {'type':'string'}}, 'required':['topic'], 'additionalProperties':False})
    async def processing_help(args):
        invalid = _validate_args(args, {'topic', 'name'})
        if invalid is not None:
            return invalid
        topic, name = args.get('topic'), args.get('name', '')
        if not isinstance(topic, str) or not topic.strip():
            return _err(
                'topic must be a non-empty string',
                code='invalid_type',
                details={'parameter': 'topic'},
            )
        topic = topic.strip().casefold()
        if name is None:
            name = ''
        if not isinstance(name, str):
            return _err(
                'name must be a string when provided',
                code='invalid_type',
                details={'parameter': 'name'},
            )
        name = name.strip().casefold()
        if topic == 'query':
            if not name:
                return _ok({
                    'kinds': list(QUERY_REGISTRY),
                    'examples': [
                        deepcopy(QUERY_REGISTRY[kind]['example'])
                        for kind in QUERY_REGISTRY
                    ],
                    'contract_source': 'query_registry',
                })
            if name not in QUERY_REGISTRY:
                return _err(
                    'Unknown query kind; available: ' + ', '.join(QUERY_REGISTRY),
                    code='unknown_query_kind',
                    details={'parameter': 'name'},
                )
            contract = query_contract(name, candidate_python_hint=candidate_python_hint)
            return _ok({
                'kind': name,
                'reader': contract['reader'],
                'description': contract['description'],
                'allowed': contract['allowed'],
                'required': contract['required'],
                'example': contract['example'],
                # Keep the historical ``parameters`` key for callers, but
                # derive it from the same complete schema used at dispatch.
                'parameters': contract['schema'],
                'schema': contract['schema'],
                'contract_source': 'query_registry',
            })
        if topic == 'native':
            import ast
            source = Path(__file__).parents[1] / 'sandbox' / 'tableflow_workbook.py'
            tree = ast.parse(source.read_text(encoding='utf8'))
            cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'Workbook')
            methods = {n.name:n for n in cls.body if isinstance(n, ast.FunctionDef) and not n.name.startswith('_')}
            factory = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'open_workbook')
            if not name:
                return _ok({'methods':list(methods), 'factory': 'open_workbook', 'usage':
                    "from tableflow_workbook import open_workbook; with open_workbook(input_path, output_path) as w: ...",
                    'not_a_com_handle': True,
                    'contract_source': 'tableflow_workbook facade'})
            if name == 'open_workbook':
                return _ok({'method': name, 'signature': _native_method_signature(factory, ast),
                    'documentation': 'Input/output must identify workbook files, not directories. Input: inputs or an explicit absolute Path in this execution\'s scratch. Destination: outputs / filename for final artifacts, or an explicit scratch / filename for intermediate drafts; never the input directory. Close one library before opening the file with another. Save the final file under outputs; scratch is never submitted. Clean context exit saves; an uncaught error rolls back. Native service activation requires an explicit tableflow_workbook import in the submitted edit/finish code or standalone entry script, even when native calls live in saved scratch scripts/helpers. Put import tableflow_workbook before invoking the helper. Imports only inside helpers or dynamic imports do not activate the service; inspect mode does not start it.',
                    'usage': ["with open_workbook(inputs['input.xlsx'], outputs / 'output.xlsx') as w: ...", "# After saving and closing an openpyxl draft:\nwith open_workbook(scratch / 'draft.xlsx', outputs / 'output.xlsx') as w: ..."],
                    'accepted_parameters': ['input_name', 'output_name'],
                    'required_parameters': ['input_name', 'output_name'],
                    'contract_source': 'tableflow_workbook facade and workbook_contract'})
            if name not in methods:
                return _err('Unknown native method; available: ' + ', '.join(methods))
            node = methods[name]
            example = _NATIVE_HELP_EXAMPLES.get(name)
            payload = {
                'method': name,
                'signature': _native_method_signature(node, ast),
                'documentation': ast.get_docstring(node) or '',
                'usage': [example] if example else [],
                'contract_source': 'tableflow_workbook facade and workbook_contract',
            }
            allowed, required = WORKBOOK_PARAMETER_CONTRACTS[name]
            payload['accepted_parameters'] = sorted(allowed)
            payload['required_parameters'] = sorted(required)
            # The thin facade has **parameters. Show the real backend's named
            # options/defaults on demand, without importing COM or inventing a
            # second allow-list. Private engine methods are never exposed.
            backend_source = Path(__file__).parents[1] / 'runtime' / 'workbook_operations.py'
            backend_tree = ast.parse(backend_source.read_text(encoding='utf8'))
            backend = next(n for n in backend_tree.body if isinstance(n, ast.ClassDef) and n.name == 'WorkbookOperations')
            implementation = next((n for n in backend.body if isinstance(n, ast.FunctionDef) and n.name == name), None)
            if implementation is not None:
                payload['execution_signature'] = _native_method_signature(implementation, ast)
            if name == 'format':
                payload['parameter_notes'] = {
                    'fill': COLOR_INPUT_DESCRIPTION,
                    'font_color': COLOR_INPUT_DESCRIPTION,
                    'bold/wrap': 'Boolean; omitted properties are unchanged.',
                    'conditional_formula': 'An Excel expression starting with =; adds a conditional rule, not a static fill. Do not combine with wrap; set wrap in a separate format operation.',
                    'number_format': 'An Excel number-format string.',
                }
                payload['capability_boundary'] = 'Merging cells is not a native format parameter. Use openpyxl merge_cells before entering the native transaction, or after the native context has closed.'
            elif name in {'chart', 'update_chart'}:
                payload['parameter_notes'] = {
                    'x_title/y_title': 'Axis title strings; empty string removes the title. Not x_axis_title/y_axis_title.',
                    'left/top/width/height': 'Individual numeric dimensions in points, not a position dict.',
                    'legend': 'Boolean; omitted leaves Excel default/existing state.',
                    'series': 'List of {sheet, x: A1 range, y: A1 range, name?: string}.',
                    'series_options': 'Optional list of {series: one-based index, kind?: column/line/area, axis_group?: primary/secondary}. Only addressed series change; use this for 2-D combinations, not kind=combo. Type/axis assignments are read back before commit.',
                    'secondary_y_title/secondary_y_axis': 'Title and axis options like y_title/y_axis, applied only to an explicitly created or existing secondary value axis.',
                    'x_axis/y_axis': 'Dict: minimum/maximum (finite number or auto), number_format (string), reverse_order (bool). Numeric x bounds require scatter; pie has no axes.',
                    'data_labels': 'Boolean, or a label-property dict. show_percentage is pie-only; enabled=False cannot specify appearance.',
                    'trendlines': 'List of type and one-based series plus supported properties. Non-stacked column/bar/line/scatter/area only. Polynomial requires order 2..6; moving_average requires period >=2 and has no equation/R-squared.',
                }
                payload['option_values'] = {
                    'kind': sorted(CHART_TYPES),
                    'subtype_by_kind': {kind: sorted(subtypes) for kind, subtypes in CHART_SUBTYPES.items()},
                    'markers': sorted(MARKER_STYLES),
                    'legend_position': sorted(LEGEND_POSITIONS),
                    'data_labels': {'fields': sorted(set(DATA_LABEL_PROPERTIES) | {'enabled', 'series'}),
                                    'position': sorted(DATA_LABEL_POSITIONS)},
                    'trendlines': {'fields': sorted(set(TRENDLINE_PROPERTIES) | {'series', 'type'}),
                                  'type': sorted(TRENDLINE_TYPES)},
                }
                payload['capability_boundary'] = '2-D column/line/area combinations and secondary-axis series are supported. No native 3-D or scatter/pie/bar combinations. Unspecified options keep existing/default appearance; do not copy optional appearance unless the task requires it.'
                payload['inspection'] = 'chart_info(sheet, name, series_properties=True) returns actual series types, source formulas and axis groups, plus secondary y-axis state; no recalculation or mutation.'
                payload['combo_example'] = {'sheet': 'Dashboard', 'name': 'AmountAndRate', 'kind': 'column',
                    'series': [{'sheet': 'Data', 'x': 'A2:A5', 'y': 'B2:B5', 'name': 'Amount'},
                               {'sheet': 'Data', 'x': 'A2:A5', 'y': 'C2:C5', 'name': 'Rate'}],
                    'series_options': [{'series': 2, 'kind': 'line', 'axis_group': 'secondary'}],
                    'secondary_y_axis': {'number_format': '0.0%'}}
            elif name == 'pivot':
                payload['parameter_notes'] = {
                    'refresh': 'False creates a new pivot using source/destination/field arguments. True refreshes an already existing named pivot; it does not create one.',
                    'rows/columns/filters': 'Lists of exact source header names; omission means no fields in that axis.',
                    'values': 'List of field/aggregate specifications. Both are required; show_as defaults to normal; caption is optional and must be nonempty and unique.',
                }
                payload['values_schema'] = {
                    'type': 'array', 'items': {'type': 'object',
                    'required': ['field', 'aggregate'], 'additionalProperties': False,
                    'properties': {'field': {'type': 'string', 'minLength': 1},
                        'aggregate': {'enum': sorted(PIVOT_AGGREGATES), 'aliases': {'avg': 'average'}},
                        'show_as': {'enum': sorted(PIVOT_DISPLAY_MODES), 'default': 'normal',
                                    'aliases': {'percentrow': 'percent_row', 'percentcolumn': 'percent_column', 'percenttotal': 'percent_total'}},
                        'caption': {'type': 'string', 'minLength': 1}}},
                }
            elif name == 'edit_axis':
                payload['parameter_notes'] = {'axis': 'row or column', 'action': 'insert or delete',
                    'index/count': 'One-based index in the current workbook; positive integer count, default 1. Do not repeat an already successful insertion/deletion.'}
            elif name == 'copy_range':
                payload['parameter_notes'] = {'mode': 'all (default), values, formulas or formats',
                    'to_address': 'An anchor preserves source shape; an explicit rectangle must be an integer repetition of the source shape. Excel translates relative references.'}
            elif name == 'filter':
                payload['parameter_notes'] = {'operator': 'omitted, and, or, or values',
                    'field': 'One-based column offset inside the header-bearing range, not the worksheet column number.',
                    'criteria': 'Excel string, e.g. =Open or >10; None clears only this field. values requires a nonempty string list. and/or require criteria and criteria2.',
                    'effect': 'Filters the list in place; it does not delete rows or create a subset table.'}
            return _ok(payload)
        return _err('topic must be query or native')

    # Internal read/help transport only. Model execution and submission are
    # exclusively owned by WorkspaceOwner and its published TOOL_SPEC.
    inspect_table.input_schema = deepcopy(CORE_INSPECTION_SCHEMA)
    return finish_tools([inspect_table, processing_help, read_observation])
