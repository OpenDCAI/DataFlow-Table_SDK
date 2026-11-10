"""Lossless paging at the MCP boundary, independent of workbook semantics.

Small replies keep their public ABI. Large replies are immutable JSON snapshots,
served as whole JSON-pointer records below the host's tool-result spill limit.
Reading a page never invokes Excel, a query, a candidate, or a model request.
"""
from __future__ import annotations

import json
import logging
import re
import threading
from collections import Counter, deque
from copy import deepcopy
from pathlib import Path
from typing import Any, Iterator

from openpyxl.utils import get_column_letter
from openpyxl.utils.cell import range_boundaries, coordinate_from_string, column_index_from_string


_PAGE_BYTES = 40_000  # Below the observed host's 50,000-character spill ceiling.
_RECORD_BYTES = 32_000
_FACT_PAGE_SHARE = 0.60
_FACT_RECORD_MAX_BYTES = 8_000
_FACT_RECORD_MIN_BYTES = 512
_REQUEST_FACTS_ENCODING = "requested_facts_delivery_v2"
_REQUEST_FACTS_ENCODINGS = {_REQUEST_FACTS_ENCODING, "requested_facts_delivery_v1"}
_PRIORITY = ("candidate_id", "input_version", "path", "status", "execution",
             "factual_blockers", "infrastructure_issues", "results", "observations",
             "cells", "ranges", "objects", "cell_contexts")
_RANGE_FIRST_KEYS = (
    "sheet", "path", "artifact_name", "candidate_id", "input_version",
    "workbook_version", "requested_range", "returned_range", "range_complete",
    "requested_range_complete", "observation_fields", "fields_unavailable",
    "window", "cell_facts", "preview", "coordinate_axes", "style_catalog",
)
_CONTEXT_KEYS = (
    "observation_index", "request_index", "kind", "request_source", "path", "artifact_name",
    "candidate_id", "input_version", "workbook_version", "status",
    "sheet", "requested_range", "returned_range", "range_complete",
    "requested_range_complete", "observation_fields", "fields_unavailable",
)
_FACT_DEFAULT_PATHS = (
    "content_kind", "date_system", "value_available", "data_type",
    "calculated_value_present", "calculation_status", "number_format",
    "display.hint", "storage.type", "storage.raw_value_present",
    "storage.raw_value_type", "storage.raw_value_exact",
)
_MISSING = object()
_RECORD_FACT_DEFAULT_SCOPE = (
    " A record's cell_fact_defaults apply only to its cells: block defaults "
    "then record defaults then explicit cell fields, overriding per field."
)
_COORDINATE_MODEL_VIEW = (
    "Cells are keyed by exact addresses. Arrays follow cell_fields; exceptions "
    "use named facts (no absent field is invented). cell_fact_defaults apply only "
    "to cells in that range/block unless explicitly overridden. All other "
    "fields and continuation refer to the original response."
)
_VALUE_ROWS_VIEW = (
    " value_rows give row numbers, start_column and successive values; objects in values are cell facts. "
    "cell_details adds exact facts to its listed cells; the same defaults still apply."
)


def _coordinate_fact_map(facts: Any) -> dict[str, Any] | None:
    """Move an explicit A1 coordinate to the key, without coercing a fact.

    Unknown/duplicate coordinates cannot be put in a map safely. In particular,
    A1 and $A$1 must not turn one source fact into an apparent override. Do not
    deduce a cell's value, type, cache or formula from its displayed text.
    """
    if not isinstance(facts, list) or not facts:
        return None
    result: dict[str, Any] = {}
    normalized: set[str] = set()
    for fact in facts:
        if not isinstance(fact, dict) or not isinstance(fact.get("cell"), str):
            return None
        cell = fact["cell"]
        coordinate = cell.replace("$", "").upper()
        if not re.fullmatch(r"\$?[A-Za-z]{1,3}\$?[1-9][0-9]*", cell):
            return None
        try:
            column, row, end_column, end_row = range_boundaries(coordinate)
        except (ValueError, TypeError):
            return None
        if (column is None or row is None or column > 16384 or row > 1048576
                or end_column != column or end_row != row or coordinate in normalized):
            return None
        normalized.add(coordinate)
        result[cell] = {key: deepcopy(value) for key, value in fact.items() if key != "cell"}
    return result


def _coordinate_fact_columns(cells: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """A labeled table for repeated field sets, not an absent-value sentinel.

    Only facts with exactly the same keys use column arrays. Exceptions remain
    named objects, so omitted metadata never becomes an invented null/blank.
    JSON value types and nested public facts are unmodified.
    """
    signatures = Counter(tuple(sorted(fact)) for fact in cells.values())
    signature, count = signatures.most_common(1)[0]
    if count < 4 or len(signature) < 2:
        return cells, []
    first = next(fact for fact in cells.values() if tuple(sorted(fact)) == signature)
    priority = ("value", "formula", "calculated_value", "value_available", "calculation_status")
    fields = [key for key in priority if key in first]
    fields += [key for key in first if key not in fields]
    packed = {cell: [fact[field] for field in fields] if tuple(sorted(fact)) == signature else fact
              for cell, fact in cells.items()}
    if _size(packed) + _size(fields) + len('"cell_fields":,') >= _size(cells):
        return cells, []
    return packed, fields


def _readable_value_rows(node: dict[str, Any]) -> dict[str, Any]:
    """Lossless value-first display, only when substantially smaller.

    This does not choose fields or read a workbook. Every existing metadata
    field remains either next to its value or in an exact equal-fact group.
    Nonordinary values retain formula/cache/error state beside the value.
    """
    cells = node.get("cells_by_address")
    if (not isinstance(cells, dict) or len(cells) < 16
            or "value_rows" in node or "cell_details" in node):
        return node
    fields = node.get("cell_fields")
    decoded = {}
    for address, fact in cells.items():
        if isinstance(fact, list):
            if (not isinstance(fields, list) or not all(isinstance(f, str) for f in fields)
                    or len(fields) != len(fact) or len(set(fields)) != len(fields)):
                return node
            fact = dict(zip(fields, fact))
        if (not isinstance(fact, dict) or "value" not in fact or isinstance(fact["value"], dict)
                or not isinstance(fact.get("storage", {}), dict)):
            return node
        decoded[address] = fact
    rows = []
    groups = {}
    defaults = node.get("cell_fact_defaults", {})
    if not isinstance(defaults, dict):
        return node
    for address, fact in decoded.items():
        try:
            col, row = coordinate_from_string(address)
            colnum = column_index_from_string(col)
        except (ValueError, TypeError):
            return node
        if address != f"{col}{row}" or not 1 <= colnum <= 16384 or not 1 <= row <= 1048576:
            return node
        detail = {k: v for k, v in fact.items() if k != "value"}
        exceptional = (
            fact.get("formula") is not None
            or fact.get("value_available", defaults.get("value_available")) is False
            or fact.get("content_kind", defaults.get("content_kind")) in ("formula", "error", "date", "datetime")
            or fact.get("data_type", defaults.get("data_type")) in ("e", "d")
            or fact.get("storage", {}).get("raw_value_exact") is False
        )
        displayed = fact["value"]
        if exceptional:
            inline = {"value", "formula", "value_available", "calculation_status", "content_kind", "data_type"}
            displayed = {k: v for k, v in fact.items() if k in inline}
            detail = {k: v for k, v in fact.items() if k not in inline}
        if rows and rows[-1]["row"] == row and rows[-1]["_last"] + 1 == colnum:
            rows[-1]["values"].append(deepcopy(displayed))
            rows[-1]["_last"] = colnum
        else:
            rows.append({"row": row, "start_column": col, "values": [deepcopy(displayed)], "_last": colnum})
        if detail:
            # No precedence/heuristic grouping: only byte-equal named facts share a group.
            key = _encode(detail)
            if key not in groups:
                groups[key] = {"cells": [], "facts": deepcopy(detail)}
            groups[key]["cells"].append(address)
    for row in rows:
        row.pop("_last")
    result = {k: deepcopy(v) for k, v in node.items() if k not in ("cells_by_address", "cell_fields")}
    result["value_rows"] = rows
    if groups:
        result["cell_details"] = list(groups.values())
    # Avoid adding a second display form for tiny or unrepetitive observations.
    return result if _size(result) + 240 < _size(node) * 0.8 else node


def _coordinate_page_record(record: dict[str, Any], block: Any) -> tuple[dict[str, Any], bool]:
    """The SAME lossless display operation used for rendering and page sizing.

    Never mutate source records. Unknown/ambiguous shapes keep their raw size.
    This changes neither record indices nor slice semantics; it is not a reader.
    """
    if (not isinstance(block, dict) or not isinstance(block.get("sheet"), str)
            or "cells_by_address" in record or "sheet" in record or "cell_fields" in record
            or "cell_fact_defaults" in record
            or not str(record.get("pointer") or "").endswith("/cell_facts")):
        return record, False
    mapped = _coordinate_fact_map(record.get("value"))
    if mapped is None:
        return record, False
    facts = record["value"]
    rendered = {key: value for key, value in record.items() if key != "value"}
    rendered["sheet"] = block["sheet"]
    cells, fields = _coordinate_fact_columns(mapped)
    rendered["cells_by_address"] = cells
    if fields:
        rendered["cell_fields"] = fields
    compacted, defaults = _compact_cell_fact_defaults(facts)
    if defaults:
        packed, columns = _coordinate_fact_columns(_coordinate_fact_map(compacted))
        candidate = {**rendered, "cells_by_address": packed, "cell_fact_defaults": defaults}
        candidate.pop("cell_fields", None)
        if columns:
            candidate["cell_fields"] = columns
        if _size(rendered) - _size(candidate) > len(_RECORD_FACT_DEFAULT_SCOPE.encode("utf-8")):
            return _readable_value_rows(candidate), True
    return _readable_value_rows(rendered), False


def error_model_text(text: str) -> str:
    """Omit redundant error aliases in direct-model text, not the public ABI.

    Each event keeps its complete error.message. Only an equal query reason or
    typed error.details.message is omitted. No reference syntax, new defaults,
    cross-event folding, history eviction or extra read is introduced. Original
    MCP payloads and durable snapshots retain every field.
    """
    if '"error"' not in text:
        return text
    prefix = "ERROR: " if text.startswith("ERROR: ") else ""

    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("Duplicate response key")
            result[key] = value
        return result

    def non_finite(value):
        raise ValueError("Non-finite response number")

    try:
        source = json.loads(text[len(prefix):], object_pairs_hook=pairs, parse_constant=non_finite)
    except (ValueError, TypeError):
        return text
    if not isinstance(source, dict):
        return text
    rendered = deepcopy(source)
    changed = False

    def diagnostic(error):
        nonlocal changed
        if not (isinstance(error, dict) and isinstance(error.get("code"), str)
                and isinstance(error.get("message"), str)):
            return
        details = error.get("details")
        if (isinstance(details, dict) and isinstance(details.get("code"), str)
                and details.get("message") == error["message"]):
            del details["message"]
            changed = True

    def query(node, is_query=False):
        nonlocal changed
        if not isinstance(node, dict):
            return
        error = node.get("error")
        if is_query and isinstance(error, dict) and isinstance(error.get("code"), str):
            diagnostic(error)
            if isinstance(node.get("reason"), str) and node["reason"] == error.get("message"):
                del node["reason"]
                changed = True
        # Never descend into cell values, preview, stdout or arbitrary details.
        for key in ("observations", "results", "ranges"):
            items = node.get(key)
            if isinstance(items, list):
                for item in items:
                    query(item, True)

    if rendered.get("schema_version") == "tableflow.processing.error.v1":
        diagnostic(rendered.get("error"))
    query(rendered)
    if rendered.get("delivery_encoding") in _REQUEST_FACTS_ENCODINGS:
        for record in rendered.get("records", []) if isinstance(rendered.get("records"), list) else []:
            if not isinstance(record, dict):
                continue
            pointer = record.get("pointer")
            if pointer == "":
                query(record.get("value"))
            elif isinstance(pointer, str) and re.fullmatch(r"(?:/(?:observations|results|ranges)/[0-9]+)+", pointer):
                query(record.get("value"), True)
            elif isinstance(pointer, str) and re.fullmatch(r"(?:/(?:observations|results|ranges)/[0-9]+)+/error", pointer):
                diagnostic(record.get("value"))
    if not changed:
        return text
    result = prefix + _encode(rendered)
    return result if len(result.encode("utf-8")) < len(text.encode("utf-8")) else text


def root_continuation_arguments(cursor: str) -> dict[str, Any]:
    """Decode a root-page cursor; it grants no access beyond observation_id."""
    if not isinstance(cursor, str) or len(cursor) > 80:
        raise ValueError("invalid observation cursor")
    match = re.fullmatch(r"(obs_[1-9][0-9]*):(0|[1-9][0-9]*)", cursor)
    if match is None:
        raise ValueError("invalid observation cursor")
    return {"observation_id": match[1], "pointer": "", "offset": int(match[2])}


def continuation_model_text(text: str) -> str:
    """Bind root next-page scope in one argument, without changing any records.

    Public MCP and snapshots keep the original arguments. Explicit subtree reads
    remain supported and retain their own offsets. Only a known root page's
    own next-page link is projected; arbitrary user JSON is never traversed.
    """
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("Duplicate key in tool response")
            result[key] = value
        return result

    def non_finite(value):
        raise ValueError("Non-finite tool response")

    try:
        page = json.loads(text, object_pairs_hook=pairs, parse_constant=non_finite)
    except (ValueError, TypeError):
        return text
    if (not isinstance(page, dict) or page.get("pointer") != ""
            or not isinstance(page.get("records"), list)
            or page.get("delivery_complete") is not False):
        return text
    link = page.get("continuation")
    if not isinstance(link, dict) or set(link) != {"tool", "arguments"} or link['tool'] != 'read_observation':
        return text
    args = link['arguments']
    if (not isinstance(args, dict) or set(args) != {'observation_id', 'pointer', 'offset'}
            or args['observation_id'] != page.get('observation_id') or args['pointer'] != ''
            or type(args['offset']) is not int or args['offset'] < 0):
        return text
    cursor = f"{args['observation_id']}:{args['offset']}"
    try:
        if root_continuation_arguments(cursor) != args:
            return text
    except ValueError:
        return text
    link['arguments'] = {'cursor': cursor}
    result = _encode(page)
    return result if len(result.encode('utf8')) <= len(text.encode('utf8')) else text


def coordinate_model_text(text: str) -> str:
    """Thin direct-controller presentation over the SAME delivered response.

    Only recognized cell-fact collections change shape: each explicit address
    becomes its fact's key. Inline repeated metadata uses the existing block
    defaults implementation. Paged records may factor metadata locally without
    changing the shared block defaults. Immutable snapshots, ranges, paging offsets,
    continuations, errors and source read completeness are unchanged. It never
    reads additional pages or a workbook, executes code, or deletes history.

    This is model text, not a replacement for the public/MCP ABI. Non-JSON,
    unknown shapes, coordinate ambiguity and an increased byte size retain
    the original response. Values/formulas and every other field are retained.
    """
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("Duplicate key in tool response")
            result[key] = value
        return result

    def non_finite(value):
        raise ValueError("Non-finite tool response")

    try:
        source = json.loads(text, object_pairs_hook=pairs, parse_constant=non_finite)
    except (ValueError, TypeError):
        return text
    if not isinstance(source, dict):
        return text
    rendered = deepcopy(source)
    changed = False
    record_defaults_used = False
    rows_used = False

    def inline_range(node):
        nonlocal changed, rows_used
        if not isinstance(node, dict):
            return
        if (isinstance(node.get("sheet"), str) and isinstance(node.get("returned_range"), str)
                and "cell_facts" in node and "cells_by_address" not in node
                and "cell_fact_defaults" not in node and "cell_fields" not in node):
            # Do not transfer cell facts from an invalid rectangle to a header
            # that would misidentify those cells. Reader coverage flags stay exact.
            try:
                c1, r1, c2, r2 = range_boundaries(node["returned_range"].replace("$", ""))
                valid = (all(type(v) is int for v in (c1, r1, c2, r2))
                         and 1 <= c1 <= c2 <= 16384 and 1 <= r1 <= r2 <= 1048576)
            except (ValueError, TypeError):
                valid = False
            facts = node.get("cell_facts")
            mapped = _coordinate_fact_map(facts) if valid else None
            if mapped is not None:
                valid = all(c1 <= range_boundaries(cell.replace("$", ""))[0] <= c2
                            and r1 <= range_boundaries(cell.replace("$", ""))[1] <= r2
                            for cell in mapped)
            if mapped is not None and valid:
                compacted, defaults = _compact_cell_fact_defaults(facts)
                node.pop("cell_facts")
                cells, fields = _coordinate_fact_columns(_coordinate_fact_map(compacted))
                node["cells_by_address"] = cells
                if fields:
                    node["cell_fields"] = fields
                if defaults:
                    node["cell_fact_defaults"] = defaults
                row_view = _readable_value_rows(node)
                if row_view is not node:
                    node.clear()
                    node.update(row_view)
                    rows_used = True
                changed = True
        # Only known query envelopes, never arbitrary user cell values/text.
        for key in ("observations", "results", "ranges"):
            items = node.get(key)
            if isinstance(items, list):
                for item in items:
                    inline_range(item)

    inline_range(rendered)
    blocks = rendered.get("blocks")
    records = rendered.get("records")
    if (rendered.get("delivery_encoding") in _REQUEST_FACTS_ENCODINGS
            and isinstance(blocks, list) and isinstance(records, list)):
        identities = {block["id"]: block for block in blocks
                      if isinstance(block, dict) and isinstance(block.get("id"), str)}
        # Duplicate block identities are ambiguous; leave page records untouched.
        if len(identities) == len(blocks):
            for record in records:
                if not isinstance(record, dict):
                    continue
                block = identities.get(record.get("block_id"))
                packed, defaults_used = _coordinate_page_record(record, block)
                if packed is not record:
                    record.clear()
                    record.update(packed)
                    rows_used |= "value_rows" in record
                    record_defaults_used |= defaults_used
                    changed = True
            # Complete inline range objects may occur inside a record's value.
            for record in records:
                if isinstance(record, dict):
                    inline_range(record.get("value"))
    if not changed:
        return text
    if "model_view" in rendered:
        return text  # Never overwrite a source/extension field.
    rendered["model_view"] = _COORDINATE_MODEL_VIEW
    if record_defaults_used:
        rendered["model_view"] += _RECORD_FACT_DEFAULT_SCOPE
    if rows_used:
        rendered["model_view"] += _VALUE_ROWS_VIEW
    try:
        result = _encode(rendered)
    except (ValueError, TypeError):
        return text
    return result if len(result.encode("utf-8")) <= len(text.encode("utf-8")) else text


def _encode(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _size(value: Any) -> int:
    return len(_encode(value).encode("utf-8"))


def _child(pointer: str, key: Any) -> str:
    return pointer + "/" + str(key).replace("~", "~0").replace("/", "~1")


def _resolve(value: Any, pointer: str) -> Any:
    if pointer and not pointer.startswith("/"):
        raise ValueError("pointer must be empty or start with '/'")
    for part in pointer.split("/")[1:]:
        if re.search(r"~(?![01])", part):
            raise ValueError("invalid JSON pointer escape")
        key = part.replace("~1", "/").replace("~0", "~")
        if isinstance(value, dict) and key in value:
            value = value[key]
        elif isinstance(value, list) and re.fullmatch(r"0|[1-9][0-9]*", key) and int(key) < len(value):
            value = value[int(key)]
        else:
            raise ValueError("pointer does not exist in this observation")
    return value


def _request_error_summary(source: Any) -> dict[str, Any] | None:
    """Expose query failures hidden behind large successful siblings.

    Traverse only query envelopes, never cell values, Excel error facts or
    user text. Originals stay at their exact pointers in the snapshot.
    """
    items: list[dict[str, Any]] = []
    total = 0

    def visit(node: Any, pointer: str, query: bool = False) -> None:
        nonlocal total
        if isinstance(node, list):
            for index, item in enumerate(node):
                visit(item, _child(pointer, index), query)
        elif isinstance(node, dict):
            error = node.get("error") if query else None
            if isinstance(error, (dict, str)) and error:
                total += 1
                detail = error if isinstance(error, dict) else {"message": error}
                entry = {"pointer": _child(pointer, "error"),
                         "code": str(detail.get("code", "query_error"))[:80],
                         "message": str(detail.get("message", "Query failed; read error pointer for details."))[:400]}
                entry["message_truncated"] = len(str(detail.get("message", ""))) > 400
                if len(items) < 8 and _size(items + [entry]) <= 2800:
                    items.append(entry)
            for key in ("observations", "results", "ranges"):
                child = node.get(key)
                if isinstance(child, (list, dict)):
                    visit(child, _child(pointer, key), True)

    visit(source, "")
    if not total:
        return None
    return {"total": total, "items": items, "omitted": total - len(items),
            "contract": "Query errors only; full errors remain at snapshot pointers. Successful facts remain in records/continuation."}


def _records(value: Any, pointer: str = "") -> Iterator[dict[str, Any]]:
    record = {"pointer": pointer, "value": value}
    if _size(record) <= _RECORD_BYTES:
        yield record
    elif isinstance(value, dict):
        keys = list(value)
        if not pointer:
            keys = [k for k in _PRIORITY if k in value] + [k for k in keys if k not in _PRIORITY]
            if "candidate_id" in value and "observations" in value:
                fatal = (value.get("execution") or {}).get("ok") is False or value.get("accepted") is False
                fatal = fatal or (value.get("accepted") is True and value.get("artifacts") == [])
                fatal = fatal or any(a.get("readable") is False for a in value.get("artifacts", []) if isinstance(a, dict))
                front = ["candidate_id"]
                errors = ["execution", "factual_blockers", "infrastructure_issues"] if fatal else ["factual_blockers", "infrastructure_issues", "execution"]
                front += errors + ["observations"] if fatal else ["observations"] + errors
                keys = [k for k in front if k in value] + [k for k in keys if k not in front]
        for key in keys:
            yield from _records(value[key], _child(pointer, key))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _records(item, _child(pointer, index))
    elif isinstance(value, str):
        # Only an individually oversized string is chunked. Never label a
        # fragment as a complete cell value/formula; offsets permit exact join.
        start = 0
        while start < len(value):
            end = min(len(value), start + 4000)
            chunk = {"pointer": pointer, "text_chunk": value[start:end],
                     "character_offset": start, "total_characters": len(value),
                     "value_complete": False, "last_chunk": end == len(value)}
            if _size(chunk) > _RECORD_BYTES:
                raise ValueError("observation pointer exceeds the page budget")
            yield chunk
            start = end
    else:
        raise ValueError("observation scalar exceeds the page budget")


def _json_equal(left: Any, right: Any) -> bool:
    """Type-sensitive equality for JSON facts (not Python bool/int equality)."""
    if type(left) is not type(right):
        return False
    try:
        return json.dumps(left, ensure_ascii=False, allow_nan=False,
                          separators=(",", ":"), sort_keys=True) == json.dumps(
            right, ensure_ascii=False, allow_nan=False, separators=(",", ":"),
            sort_keys=True,
        )
    except (TypeError, ValueError):
        return False


def _preview_is_reconstructed_by_facts(value: dict[str, Any]) -> bool:
    """Prove that complete typed cell facts reproduce the matrix exactly."""
    preview = value.get("preview")
    facts = value.get("cell_facts")
    returned_range = value.get("returned_range")
    if (not isinstance(preview, list) or not isinstance(facts, list)
            or not isinstance(returned_range, str) or value.get("range_complete") is not True
            or value.get("cell_facts_truncated") is True):
        return False
    window = value.get("window")
    if isinstance(window, dict) and window.get("truncated") is True:
        return False
    try:
        min_col, min_row, max_col, max_row = range_boundaries(returned_range.replace("$", ""))
    except (TypeError, ValueError):
        return False
    row_count, column_count = max_row - min_row + 1, max_col - min_col + 1
    if len(preview) != row_count or any(
        not isinstance(row, list) or len(row) != column_count for row in preview
    ) or len(facts) != row_count * column_count:
        return False
    facts_by_cell: dict[str, dict[str, Any]] = {}
    for fact in facts:
        if not isinstance(fact, dict) or not isinstance(fact.get("cell"), str):
            return False
        coordinate = fact["cell"].replace("$", "").upper()
        if coordinate in facts_by_cell:
            return False
        facts_by_cell[coordinate] = fact
    if "coordinate_axes" in value:
        axes = value.get("coordinate_axes")
        if not isinstance(axes, dict) or set(axes) != {"rows", "columns"}:
            return False
        rows, columns = axes.get("rows"), axes.get("columns")
        expected_rows = list(range(min_row, max_row + 1))
        expected_columns = [get_column_letter(column) for column in range(min_col, max_col + 1)]
        if not _json_equal(rows, expected_rows) or not _json_equal(columns, expected_columns):
            return False
    for row_index, row in enumerate(preview):
        for column_index, displayed in enumerate(row):
            cell = f"{get_column_letter(min_col + column_index)}{min_row + row_index}"
            fact = facts_by_cell.get(cell)
            if fact is None:
                return False
            if isinstance(fact.get("formula"), str):
                reconstructed = fact["formula"]
            elif "value" in fact:
                reconstructed = fact["value"]
            elif "calculated_value" in fact and fact.get("value_available") is True:
                reconstructed = fact["calculated_value"]
            else:
                return False
            if not _json_equal(displayed, reconstructed):
                return False
    return True


def _compact_redundant_range_views(payload: Any) -> tuple[Any, int]:
    """Remove only a matrix proven exactly reconstructible from full cell facts."""
    if not isinstance(payload, dict):
        return payload, 0
    compacted = deepcopy(payload)
    removed_bytes = 0

    def visit(node: Any) -> None:
        nonlocal removed_bytes
        if isinstance(node, list):
            for item in node:
                visit(item)
            return
        if not isinstance(node, dict):
            return
        if _preview_is_reconstructed_by_facts(node):
            preview = node.pop("preview")
            axes = node.pop("coordinate_axes", None)
            removed_bytes += _size(preview) + (_size(axes) if axes is not None else 0)
            node["preview_reconstructed_from_cell_facts"] = True
        for key in ("observations", "results", "ranges"):
            if key in node:
                visit(node[key])

    visit(compacted)
    if removed_bytes <= 0 or _size(compacted) >= _size(payload):
        return payload, 0
    return compacted, removed_bytes


def _source_read_complete(source: Any) -> bool | None:
    """Tri-state reader completeness; transport completion is reported separately."""
    seen = False
    incomplete = False
    unknown = False

    def visit(node: Any) -> None:
        nonlocal seen, incomplete, unknown
        if isinstance(node, list):
            for item in node:
                visit(item)
        elif isinstance(node, dict):
            for key in ("range_complete", "requested_range_complete", "read_complete"):
                if key in node:
                    seen = True
                    if node[key] is False:
                        incomplete = True
                    elif node[key] is not True:
                        unknown = True
            if node.get("cell_facts_truncated") is True or node.get("truncated") is True:
                seen = True
                incomplete = True
            if "error" in node and node.get("error") not in (None, "", False):
                seen = True
                incomplete = True
            for key in ("observations", "results", "ranges"):
                if key in node:
                    visit(node[key])

    visit(source)
    if incomplete:
        return False
    if unknown or not seen:
        return None
    return True


_LEVEL_NAMES = ("identity", "observation", "result", "range")


def _context_value(*nodes: Any) -> dict[str, Any]:
    """Merge per-scope context without letting an inner scope win silently.

    The block manifest is flat, so one key holds only one value. When two
    scopes disagree, keep the outer value under a level-qualified name as well
    -- the rule already applied to `request_index` as
    `observation_request_index`.
    """
    context: dict[str, Any] = {}
    origins: dict[str, list[int]] = {}
    for level, node in enumerate(nodes):
        if not isinstance(node, dict):
            continue
        for key in _CONTEXT_KEYS:
            if key not in node or node[key] is None:
                continue
            if key in context and _json_equal(context[key], node[key]):
                # Equal intermediate scopes must not erase earlier provenance:
                # a later conflicting scope needs all shadowed identities.
                origins[key].append(level)
                continue
            if key in context:
                for outer_level in origins[key]:
                    context[f"{_LEVEL_NAMES[outer_level]}_{key}"] = context[key]
            context[key] = node[key]
            origins[key] = [level]
    return context


def _cell_row(fact: Any) -> int | None:
    if not isinstance(fact, dict):
        return None
    cell = str(fact.get("cell") or "").replace("$", "")
    match = re.fullmatch(r"[A-Za-z]{1,3}([1-9][0-9]*)", cell)
    return int(match.group(1)) if match else None


def _value_at_path(value: dict[str, Any], path: str) -> Any:
    current: Any = value
    for part in path.split("."):
        if not isinstance(current, dict) or part not in current:
            return _MISSING
        current = current[part]
    return current


def _remove_path(value: dict[str, Any], path: str) -> None:
    parts = path.split(".")
    parents: list[tuple[dict[str, Any], str]] = []
    current: Any = value
    for part in parts[:-1]:
        if not isinstance(current, dict) or not isinstance(current.get(part), dict):
            return
        parents.append((current, part))
        current = current[part]
    if not isinstance(current, dict):
        return
    current.pop(parts[-1], None)
    for parent, key in reversed(parents):
        child = parent.get(key)
        if isinstance(child, dict) and not child:
            parent.pop(key, None)
        else:
            break


def _set_path(value: dict[str, Any], path: str, item: Any) -> None:
    parts = path.split(".")
    current = value
    for part in parts[:-1]:
        current = current.setdefault(part, {})
    current[parts[-1]] = deepcopy(item)


def _compact_cell_fact_defaults(facts: list[Any], *, repeated_metadata: bool = True) -> tuple[list[Any], dict[str, Any]]:
    """Share repeated approved metadata; explicit per-cell exceptions win.

    Only paths present on EVERY cell qualify: a missing field is not an
    implicit value. Values/formulas/coordinates are never defaulted. This is
    the existing block-default/explicit-override contract, not a new encoding.
    """
    if len(facts) < 2 or any(not isinstance(fact, dict) for fact in facts):
        return facts, {}
    compacted = deepcopy(facts)
    defaults: dict[str, Any] = {}
    for path in _FACT_DEFAULT_PATHS:
        values = [_value_at_path(fact, path) for fact in facts]
        if any(value is _MISSING for value in values):
            continue
        if any(isinstance(value, (dict, list)) for value in values):
            continue
        # JSON keys keep false distinct from 0, and integers from floats.
        encoded_values = [_encode(value) for value in values]
        most_common, count = Counter(encoded_values).most_common(1)[0]
        if not repeated_metadata and count != len(values):
            continue  # Historical v1 continuation offsets require uniform-only packing.
        # Mixed availability/calculation/precision states remain explicit;
        # keep critical unavailable/error exceptions visible without inheritance.
        if path in {"value_available", "calculated_value_present", "calculation_status",
                    "storage.raw_value_present", "storage.raw_value_exact"} and count != len(values):
            continue
        if count < 2:
            continue
        _set_path(defaults, path, json.loads(most_common))
        for fact, encoded_value in zip(compacted, encoded_values):
            if encoded_value == most_common:
                _remove_path(fact, path)
    if not defaults:
        return facts, {}
    if _size(compacted) + _size(defaults) >= _size(facts):
        return facts, {}
    return compacted, defaults


def _table_records(
    value: Any,
    pointer: str,
    block_id: str,
    fact_record_bytes: int = _RECORD_BYTES,
) -> Iterator[dict[str, Any]]:
    """Versioned records; complete rows of cell facts stay together when possible."""
    record = {"pointer": pointer, "value": value, "block_id": block_id}
    is_cell_facts = (
        pointer.endswith("/cell_facts") and isinstance(value, list)
        and bool(value) and all(isinstance(item, dict) for item in value)
    )
    if is_cell_facts and _size(record) <= fact_record_bytes:
        yield record
        return
    if not is_cell_facts and _size(record) <= _RECORD_BYTES:
        yield record
        return
    if isinstance(value, dict):
        keys = list(value)
        if "cell_facts" in value and "returned_range" in value:
            keys = [key for key in _RANGE_FIRST_KEYS if key in value]
            keys += [key for key in value if key not in keys]
        for key in keys:
            yield from _table_records(value[key], _child(pointer, key), block_id, fact_record_bytes)
    elif isinstance(value, list):
        if pointer.endswith("/cell_facts") and value and all(isinstance(item, dict) for item in value):
            index = 0
            while index < len(value):
                row = _cell_row(value[index])
                end = index + 1
                if row is not None:
                    while end < len(value) and _cell_row(value[end]) == row:
                        end += 1
                group_start = index
                while group_start < end:
                    group_end = group_start + 1
                    while group_end <= end:
                        candidate = {
                            "pointer": pointer,
                            "slice": {"start": group_start, "end": group_end, "total": len(value)},
                            "value": value[group_start:group_end],
                            "block_id": block_id,
                        }
                        if _size(candidate) > min(_RECORD_BYTES, fact_record_bytes):
                            break
                        group_end += 1
                    if group_end == group_start + 1:
                        yield from _table_records(
                            value[group_start], _child(pointer, group_start), block_id, fact_record_bytes
                        )
                        group_start += 1
                    else:
                        group_end -= 1
                        yield {
                            "pointer": pointer,
                            "slice": {"start": group_start, "end": group_end, "total": len(value)},
                            "value": value[group_start:group_end],
                            "block_id": block_id,
                        }
                        group_start = group_end
                index = end
        else:
            for index, item in enumerate(value):
                yield from _table_records(item, _child(pointer, index), block_id, fact_record_bytes)
    elif isinstance(value, str):
        start = 0
        while start < len(value):
            end = min(len(value), start + 4000)
            chunk = {"pointer": pointer, "text_chunk": value[start:end],
                     "character_offset": start, "total_characters": len(value),
                     "value_complete": False, "last_chunk": end == len(value),
                     "block_id": block_id}
            if _size(chunk) > _RECORD_BYTES:
                raise ValueError("observation pointer exceeds the page budget")
            yield chunk
            start = end
    else:
        raise ValueError("observation scalar exceeds the page budget")


def _request_fact_units(source: dict[str, Any], *, repeated_metadata: bool = True) -> tuple[
    list[dict[str, Any]],
    list[tuple[str, Iterator[dict[str, Any]], dict[str, Any]]],
    list[tuple[str, Iterator[dict[str, Any]], dict[str, Any]]],
    list[dict[str, Any]],
]:
    """Split a structured observation into request/range lanes without changing facts."""
    observations = source.get("observations")
    if not isinstance(observations, list):
        raise ValueError("request facts encoding requires an observations list")
    fact_lane_count = 0
    for observation in observations:
        if not isinstance(observation, dict) or not isinstance(observation.get("results"), list):
            continue
        for result in observation["results"]:
            if not isinstance(result, dict) or not isinstance(result.get("ranges"), list):
                continue
            fact_lane_count += sum(
                1 for item in result["ranges"]
                if isinstance(item, dict) and isinstance(item.get("cell_facts"), list)
                and item["cell_facts"]
            )
    fact_record_bytes = _RECORD_BYTES
    if fact_lane_count > 1:
        share = int(_PAGE_BYTES * _FACT_PAGE_SHARE / fact_lane_count)
        fact_record_bytes = max(_FACT_RECORD_MIN_BYTES, min(_FACT_RECORD_MAX_BYTES, share))
    identity = {key: source[key] for key in ("candidate_id", "input_version", "path") if key in source}
    prelude: list[dict[str, Any]] = []
    postlude: list[dict[str, Any]] = []
    fatal = (source.get("accepted") is False or (source.get("execution") or {}).get("ok") is False
             or (source.get("accepted") is True and source.get("artifacts") == []))
    if any(isinstance(item, dict) and item.get("readable") is False
           for item in source.get("artifacts") or []):
        fatal = True
    keys = list(source)
    if "candidate_id" in source and "observations" in source:
        errors = [key for key in ("execution", "factual_blockers", "infrastructure_issues") if key in source]
        before = ["candidate_id"] + (errors if fatal else [])
        after = [key for key in keys if key not in set(before + ["observations"])]
        for key in before:
            prelude.extend(_records(source[key], _child("", key)))
        for key in after:
            postlude.extend(_records(source[key], _child("", key)))
    else:
        before_keys = [key for key in ("candidate_id", "input_version", "path", "status") if key in source]
        after_keys = [key for key in keys if key not in set(before_keys + ["observations"])]
        for key in before_keys:
            prelude.extend(_records(source[key], _child("", key)))
        for key in after_keys:
            postlude.extend(_records(source[key], _child("", key)))

    lanes: list[tuple[str, Iterator[dict[str, Any]], dict[str, Any]]] = []
    extra_lanes: list[tuple[str, Iterator[dict[str, Any]], dict[str, Any]]] = []
    lane_number = 0

    def add_lane(
        value: Any,
        pointer: str,
        context: dict[str, Any],
        *,
        extra: bool = False,
        block_id: str | None = None,
    ) -> None:
        nonlocal lane_number
        if block_id is None:
            block_id = f"b{lane_number}"
            lane_number += 1
        destination = extra_lanes if extra else lanes
        destination.append((
            block_id, iter(_table_records(value, pointer, block_id, fact_record_bytes)), context
        ))

    def add_metadata_fields(node: dict[str, Any], pointer: str, *, excluded: set[str]) -> None:
        # Identity and range headers are carried once in the block manifest;
        # other values remain exact pointer-addressable records, but are
        # postlude material so they cannot consume a page before range facts.
        header_keys = set(_CONTEXT_KEYS)
        field_keys = [key for key in node if key not in excluded and key not in header_keys]
        field_keys = [key for key in field_keys if key == "error"] + [
            key for key in field_keys if key != "error"
        ]
        for key in field_keys:
            postlude.extend(_records(node[key], _child(pointer, key)))

    for observation_index, observation in enumerate(observations):
        obs_pointer = _child("/observations", observation_index)
        if not isinstance(observation, dict):
            add_lane(observation, obs_pointer, {**identity, "request_index": observation_index})
            continue
        context_observation = {**observation, "observation_index": observation_index}
        context_base = _context_value(identity, context_observation)
        results = observation.get("results")
        if not isinstance(results, list):
            add_lane(observation, obs_pointer, context_base or {**identity, "request_index": observation_index})
            continue
        if not results:
            # A zero-result request is still a result: carry its exact source
            # object so request identity and the empty collection reach the model.
            add_lane(observation, obs_pointer, context_base or {**identity, "request_index": observation_index})
            continue
        add_metadata_fields(observation, obs_pointer, excluded={"results"})
        for result_index, result in enumerate(results):
            result_pointer = _child(_child(obs_pointer, "results"), result_index)
            context_result = _context_value(identity, context_observation, result)
            ranges = result.get("ranges") if isinstance(result, dict) else None
            if isinstance(ranges, list):
                if not ranges:
                    # Preserve an explicit empty range result and its identity.
                    add_lane(result, result_pointer, context_result or context_base or identity)
                    continue
                add_metadata_fields(result, result_pointer, excluded={"ranges"})
                for range_index, range_item in enumerate(ranges):
                    range_pointer = _child(_child(result_pointer, "ranges"), range_index)
                    context = _context_value(identity, context_observation, result, range_item)
                    context.setdefault("request_index", observation.get("request_index", observation_index))
                    context["result_index"] = result_index
                    context["range_index"] = range_index
                    observation_request_index = observation.get("request_index")
                    range_request_index = range_item.get("request_index") if isinstance(range_item, dict) else None
                    if (observation_request_index is not None and range_request_index is not None
                            and not _json_equal(observation_request_index, range_request_index)):
                        # These are different source scopes: the observation
                        # sequence index and the range-item request index.
                        # Preserve both instead of silently letting the inner
                        # value overwrite the outer one in a flat manifest.
                        context["observation_request_index"] = observation_request_index
                    if isinstance(range_item, dict) and isinstance(range_item.get("cell_facts"), list):
                        # Requested coordinate facts are their own primary lane.
                        # The remaining matrix/diagnostic view stays available
                        # afterwards and is never silently discarded.
                        range_block_id = f"b{lane_number}"
                        lane_number += 1
                        delivered_facts, fact_defaults = _compact_cell_fact_defaults(
                            range_item["cell_facts"], repeated_metadata=repeated_metadata
                        )
                        if fact_defaults:
                            context["cell_fact_defaults"] = fact_defaults
                        add_lane(
                            delivered_facts,
                            _child(range_pointer, "cell_facts"),
                            context,
                            block_id=range_block_id,
                        )
                        # Keep exact JSON-pointer semantics: a record at the
                        # range pointer must not masquerade as the complete
                        # range object after cell_facts and headers have been
                        # split into their own delivery lanes.
                        for key, value in range_item.items():
                            if key in set(_CONTEXT_KEYS) | {"cell_facts"}:
                                continue
                            add_lane(
                                value,
                                _child(range_pointer, key),
                                context,
                                extra=True,
                                block_id=range_block_id,
                            )
                    else:
                        add_lane(range_item, range_pointer, context)
            else:
                add_lane(result, result_pointer, context_result)
    return prelude, lanes, extra_lanes, postlude


def _request_fact_records(source: dict[str, Any], *, repeated_metadata: bool = True) -> Iterator[tuple[dict[str, Any], dict[str, Any] | None]]:
    prelude, lanes, extra_lanes, postlude = _request_fact_units(source, repeated_metadata=repeated_metadata)
    for record in prelude:
        yield record, None
    queue = deque(lanes)
    while queue:
        block_id, records, context = queue.popleft()
        try:
            record = next(records)
        except StopIteration:
            continue
        yield record, {"id": block_id, **context}
        queue.append((block_id, records, context))
    queue = deque(extra_lanes)
    while queue:
        block_id, records, context = queue.popleft()
        try:
            record = next(records)
        except StopIteration:
            continue
        yield record, {"id": block_id, **context}
        queue.append((block_id, records, context))
    for record in postlude:
        yield record, None


class _RequestFactCursor:
    """Keep sequential continuation reads linear within one transport session."""

    def __init__(self, source: dict[str, Any], *, repeated_metadata: bool = True):
        self.source = source
        self.repeated_metadata = repeated_metadata
        self.iterator = iter(_request_fact_records(source, repeated_metadata=repeated_metadata))
        self.next_index = 0
        self.pending: tuple[int, tuple[dict[str, Any], dict[str, Any] | None]] | None = None
        self.exhausted = False
        self.lock = threading.Lock()

    def seek(self, offset: int) -> None:
        if (self.next_index == offset
                or (self.pending is not None and self.pending[0] == offset)):
            return
        self.iterator = iter(_request_fact_records(self.source, repeated_metadata=self.repeated_metadata))
        self.next_index = 0
        self.pending = None
        self.exhausted = False
        while self.next_index < offset:
            try:
                next(self.iterator)
            except StopIteration as exc:
                self.exhausted = True
                raise ValueError("offset exceeds observation record count") from exc
            self.next_index += 1

    def take(self) -> tuple[int, tuple[dict[str, Any], dict[str, Any] | None]] | None:
        if self.pending is not None:
            item = self.pending
            self.pending = None
            self.next_index = item[0] + 1
            return item
        if self.exhausted:
            return None
        try:
            pair = next(self.iterator)
        except StopIteration:
            self.exhausted = True
            return None
        index = self.next_index
        self.next_index += 1
        return index, pair

    def put_back(self, index: int, pair: tuple[dict[str, Any], dict[str, Any] | None]) -> None:
        self.pending = (index, pair)
        self.next_index = index


def _page_text_coordinates(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Address literal text in already-delivered matrices; never infer labels.

    This is an optional redundant display aid, not a new source fact or query.
    Only validated rectangular previews qualify. Formula strings, missing
    values and malformed axes are not interpreted. The caller uses leftover
    page space only, so requested facts/continuations cannot be displaced.
    """
    found: list[dict[str, Any]] = []

    def visit(node: Any, pointer: str) -> None:
        if not isinstance(node, dict):
            return
        preview, axes = node.get("preview"), node.get("coordinate_axes")
        if (isinstance(preview, list) and isinstance(axes, dict)
                and isinstance(node.get("sheet"), str)
                and isinstance(node.get("returned_range"), str)):
            try:
                c1, r1, c2, r2 = range_boundaries(node["returned_range"])
                # Validate against the materialized preview BEFORE building
                # axes: a sparse/invalid huge declared rectangle is not a
                # reason for an annotation helper to allocate millions of rows.
                valid_shape = (len(preview) == r2 - r1 + 1 and all(
                    isinstance(row, list) and len(row) == c2 - c1 + 1 for row in preview))
                rows = list(range(r1, r2 + 1)) if valid_shape else []
                cols = [get_column_letter(c) for c in range(c1, c2 + 1)] if valid_shape else []
            except (TypeError, ValueError):
                rows, cols = [], []
            if (rows and cols and _json_equal(axes.get("rows"), rows)
                    and _json_equal(axes.get("columns"), cols)
                    and len(preview) == len(rows)
                    and all(isinstance(row, list) and len(row) == len(cols) for row in preview)):
                cells = {f"{col}{row_number}": value
                         for row_number, row in zip(rows, preview)
                         for col, value in zip(cols, row)
                         if isinstance(value, str) and value and not value.startswith("=")}
                if cells:
                    found.append({"source_pointer": pointer, "sheet": node["sheet"],
                                  "text_cells_by_address": cells})
        for key in ("observations", "results", "ranges"):
            children = node.get(key)
            if isinstance(children, list):
                for index, child in enumerate(children):
                    visit(child, _child(_child(pointer, key), index))

    for record in records:
        visit(record.get("value"), str(record.get("pointer") or ""))
    return found


class _ModelPresentationSizingError(Exception):
    """A display/budget failure may fall back, never invalidate execution."""


class ObservationTransport:
    """One store per runtime; durable under the existing private probe root."""

    def __init__(self, directory: Path | None = None, *, model_text_budget: bool = False):
        if type(model_text_budget) is not bool:
            raise ValueError("model_text_budget must be a boolean")
        self.directory = directory
        # Only direct controllers use the known coordinate renderer. Public MCP
        # retains the raw 40KB contract. Snapshots and the record generator are
        # identical: continuation indices retain their meaning across modes.
        self.model_text_budget = model_text_budget
        self._snapshots: dict[str, str] = {}
        self._warnings: dict[str, str] = {}
        self._delivery_modes: dict[str, str | None] = {}
        self._request_cursors: dict[str, _RequestFactCursor] = {}
        self._next_id = 1
        self._lock = threading.Lock()

    def publish(self, payload: Any) -> dict[str, Any]:
        return self.read(self.store(payload)["observation_id"])

    def store(self, payload: Any) -> dict[str, Any]:
        """Save an immutable public snapshot without materializing its first page."""
        compacted, _removed_bytes = _compact_redundant_range_views(payload)
        snapshot = _encode(compacted)
        delivery_mode = (
            _REQUEST_FACTS_ENCODING
            if isinstance(compacted, dict) and isinstance(compacted.get("observations"), list)
            else None
        )
        with self._lock:
            while True:
                identity = f"obs_{self._next_id}"
                self._next_id += 1
                if self.directory is not None:
                    try:
                        if self.directory.is_symlink() or getattr(self.directory, "is_junction", lambda: False)():
                            raise OSError("observation directory must not be a link")
                        self.directory.mkdir(parents=True, exist_ok=True)
                        marker = self.directory / f"{identity}.delivery.json"
                        if marker.exists():
                            continue
                        with (self.directory / f"{identity}.json").open("x", encoding="utf-8") as stream:
                            stream.write(snapshot)
                        if delivery_mode:
                            try:
                                with marker.open("x", encoding="utf-8") as stream:
                                    stream.write(_encode({"schema_version": delivery_mode}))
                            except OSError as exc:
                                # A missing/invalid marker means legacy offsets.
                                # Use that same behavior immediately and after restart.
                                delivery_mode = None
                                self._warnings[identity] = (
                                    f"delivery_version_not_durable:{type(exc).__name__}"
                                )
                    except FileExistsError:
                        if self.directory.is_dir():
                            continue  # Only an existing snapshot reserves an id.
                        self._warnings[identity] = "snapshot_not_durable:FileExistsError"
                    except OSError as exc:
                        # Observation persistence is not candidate execution.
                        # Keep same-session access; report the recovery boundary.
                        self._warnings[identity] = f"snapshot_not_durable:{type(exc).__name__}"
                else:
                    self._warnings[identity] = "snapshot_lifetime:current_tool_session"
                self._snapshots[identity] = snapshot
                self._delivery_modes[identity] = delivery_mode
                break
        reference = {"observation_id": identity}
        if identity in self._warnings:
            reference["persistence_warning"] = self._warnings[identity]
        return reference

    def read(self, observation_id: str, *, pointer: str = "", offset: int = 0) -> dict[str, Any]:
        try:
            return self._read(observation_id, pointer=pointer, offset=offset,
                              model_text_budget=self.model_text_budget)
        except _ModelPresentationSizingError:
            logging.getLogger(__name__).warning(
                "observation_presentation_raw_page_fallback id=%s pointer=%s offset=%s",
                observation_id, pointer, offset, exc_info=True,
            )
            # The same immutable record indices permit a lossless raw-budget
            # replay. No workbook read, execution, provider request or submission
            # is repeated. Cursor.seek restores the original requested offset.
            return self._read(observation_id, pointer=pointer, offset=offset,
                              model_text_budget=False)

    def _read(self, observation_id: str, *, pointer: str, offset: int,
              model_text_budget: bool) -> dict[str, Any]:
        if not isinstance(observation_id, str) or not re.fullmatch(r"obs_[1-9][0-9]*", observation_id):
            raise ValueError("invalid observation_id")
        if not isinstance(pointer, str):
            raise ValueError("pointer must be a string")
        if type(offset) is not int or offset < 0:
            raise ValueError("offset must be a non-negative integer")
        snapshot = self._snapshots.get(observation_id)
        if snapshot is None:
            if self.directory is None:
                raise ValueError("unknown observation_id")
            path = self.directory / f"{observation_id}.json"
            if (self.directory.is_symlink() or getattr(self.directory, "is_junction", lambda: False)()
                    or path.is_symlink() or getattr(path, "is_junction", lambda: False)()):
                raise ValueError("observation path must not be a link")
            try:
                snapshot = path.read_text(encoding="utf-8")
            except OSError as exc:
                raise ValueError("observation snapshot unavailable") from exc
        delivery_mode = self._delivery_modes.get(observation_id, _MISSING)
        if delivery_mode is _MISSING:
            delivery_mode = None
            if self.directory is not None:
                marker = self.directory / f"{observation_id}.delivery.json"
                if (self.directory.is_symlink() or getattr(self.directory, "is_junction", lambda: False)()
                        or marker.is_symlink() or getattr(marker, "is_junction", lambda: False)()):
                    raise ValueError("observation delivery marker must not be a link")
                try:
                    marker_value = json.loads(marker.read_text(encoding="utf-8"))
                    if isinstance(marker_value, dict) and marker_value.get("schema_version") in _REQUEST_FACTS_ENCODINGS:
                        delivery_mode = marker_value["schema_version"]
                except (OSError, ValueError, json.JSONDecodeError):
                    # Old snapshots intentionally have no marker and retain
                    # their original _records/offset interpretation.
                    delivery_mode = None
            self._delivery_modes[observation_id] = delivery_mode
        cursor: _RequestFactCursor | None = None
        if delivery_mode in _REQUEST_FACTS_ENCODINGS and not pointer:
            with self._lock:
                cursor = self._request_cursors.get(observation_id)
        source = cursor.source if cursor is not None else json.loads(snapshot)
        selected = _resolve(source, pointer)
        page: dict[str, Any] = {
            "observation_id": observation_id, "pointer": pointer, "offset": offset,
            "delivery_complete": True, "records": [],
            "page_contract": "Exact snapshot records at JSON pointers; read continuation for omitted records. Not a new workbook read or execution.",
        }
        if delivery_mode in _REQUEST_FACTS_ENCODINGS and not pointer:
            page["delivery_encoding"] = delivery_mode
            page["page_complete"] = True
            page["source_read_complete"] = _source_read_complete(source)
            page["requested_facts_complete"] = False
            page["blocks"] = []
            page["page_contract"] = (
                "Exact snapshot records at JSON pointers; reading a page is not a new workbook read or "
                "execution. Request-first, lossless fact records. Each block identifies the original "
                "request/range; slice records contain exactly the indexed cell-fact segment. If a block has "
                "cell_fact_defaults, those shared metadata values apply to each cell fact unless that cell "
                "explicitly overrides them. A context key whose value differs between the observation and a "
                "deeper result or range is also carried under a level-qualified key such as observation_kind. "
                "Follow continuation to receive all snapshot facts."
            )
            if delivery_mode == "requested_facts_delivery_v1":
                page["page_contract"] = page["page_contract"].replace("those shared metadata", "those uniform metadata")
        if isinstance(source, dict):
            page["source_identity"] = {key: source[key] for key in ("candidate_id", "input_version") if key in source}
        if observation_id in self._warnings:
            page["persistence_warning"] = self._warnings[observation_id]
        if not pointer and offset == 0:
            summary = _request_error_summary(source)
            if summary:
                # Requested facts remain first in serialized order. A bounded
                # notification prevents later failed requests becoming silent.
                page["request_errors"] = summary
        presented_budget = model_text_budget and delivery_mode == _REQUEST_FACTS_ENCODING and not pointer
        page_bytes = _size(page)
        raw_page_bytes = page_bytes
        if presented_budget:
            # Reserve the largest possible renderer explanation ONCE. Individual
            # record sizes are additive, so no O(page_size**2) full-page rendering
            # is needed while packing. Unknown records retain their raw size.
            page_bytes += _size({"model_view": _COORDINATE_MODEL_VIEW + _RECORD_FACT_DEFAULT_SCOPE}) - 1
        found = 0
        record_iterator = None if delivery_mode in _REQUEST_FACTS_ENCODINGS and not pointer else (
            (record, None) for record in _records(selected, pointer)
        )
        if delivery_mode in _REQUEST_FACTS_ENCODINGS and not pointer and cursor is None:
            with self._lock:
                cursor = self._request_cursors.get(observation_id)
                if cursor is None:
                    cursor = _RequestFactCursor(source, repeated_metadata=delivery_mode == _REQUEST_FACTS_ENCODING)
                    self._request_cursors[observation_id] = cursor
        used_blocks: dict[str, dict[str, Any]] = {}

        def append_record(index: int, pair: tuple[dict[str, Any], dict[str, Any] | None]) -> bool:
            nonlocal page_bytes, raw_page_bytes, found
            found = max(found, index + 1)
            record, block = pair
            block_id = block.get("id") if isinstance(block, dict) else None
            if block_id:
                record = {**record, "block_id": block_id}
            new_block = block if block_id and block_id not in used_blocks else None
            try:
                presented_record = _coordinate_page_record(record, block)[0] if presented_budget else record
            except Exception as exc:
                raise _ModelPresentationSizingError("Cannot size the displayed record") from exc
            # Compact JSON adds exactly one comma between records. Do not
            # repeatedly serialize all records already accepted on this page.
            raw_record_bytes = _size(record)
            overhead_bytes = bool(page["records"]) + (
                _size(block) + bool(used_blocks) if new_block is not None else 0)
            trial_bytes = (
                page_bytes + (raw_record_bytes if presented_record is record else _size(presented_record))
                + overhead_bytes
            )
            raw_trial_bytes = raw_page_bytes + raw_record_bytes + overhead_bytes
            # coordinate_model_text itself never grows the raw text. Reserving
            # its explanation must not shrink uncompressible/object pages.
            # Either representation fitting is therefore sufficient.
            budget_bytes = min(trial_bytes, raw_trial_bytes) if presented_budget else trial_bytes
            if budget_bytes > _PAGE_BYTES - 512:
                if not page["records"]:
                    raise ValueError("observation identity exceeds the page budget")
                page["delivery_complete"] = False
                if delivery_mode in _REQUEST_FACTS_ENCODINGS and not pointer:
                    page["page_complete"] = False
                page["continuation"] = {"tool": "read_observation", "arguments": {
                    "observation_id": observation_id, "pointer": pointer, "offset": index,
                }}
                return False
            page["records"].append(record)
            if new_block is not None:
                used_blocks[block_id] = block
            page_bytes = trial_bytes
            raw_page_bytes = raw_trial_bytes
            return True

        if cursor is not None:
            with cursor.lock:
                cursor.seek(offset)
                while True:
                    item = cursor.take()
                    if item is None:
                        found = cursor.next_index
                        break
                    index, pair = item
                    if not append_record(index, pair):
                        cursor.put_back(index, pair)
                        found = index
                        break
                if page["delivery_complete"]:
                    with self._lock:
                        if self._request_cursors.get(observation_id) is cursor:
                            self._request_cursors.pop(observation_id, None)
        else:
            assert record_iterator is not None
            for index, pair in enumerate(record_iterator):
                found = index + 1
                if index < offset:
                    continue
                if not append_record(index, pair):
                    break
        if delivery_mode in _REQUEST_FACTS_ENCODINGS and not pointer:
            page["blocks"] = list(used_blocks.values())
            # This is transport completeness for facts present in the saved
            # reader response. Reader completeness is a separate field: an
            # incomplete source read can still be delivered losslessly.
            page["requested_facts_complete"] = bool(page["delivery_complete"])
        if offset > found:
            raise ValueError("offset exceeds observation record count")
        def delivered_size(value: dict[str, Any]) -> int:
            if not presented_budget:
                return _size(value)
            try:
                return len(coordinate_model_text(_encode(value)).encode("utf-8"))
            except Exception as exc:
                raise _ModelPresentationSizingError("Cannot size the displayed page") from exc

        if delivered_size(page) > _PAGE_BYTES:
            if presented_budget:
                raise _ModelPresentationSizingError("Displayed page exceeds budget")
            raise ValueError("observation page exceeds budget")
        # Append only AFTER the page and continuation are fixed. If the full
        # aid does not fit, omit it wholesale; never truncate source facts or
        # trade a further page/model call for the redundant index.
        coordinates = _page_text_coordinates(page["records"])
        if coordinates and _size(coordinates) <= 4096:
            trial = {**page, "preview_text_coordinates": coordinates}
            if delivered_size(trial) <= _PAGE_BYTES:
                page = trial
        return page

    def encode_reply(self, payload: Any) -> str:
        # Small replies remain byte-identical unless a valid matrix can receive
        # a same-page address aid. Internal/source fact shapes are untouched.
        original = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, allow_nan=False)
        if len(original.encode("utf-8")) <= _PAGE_BYTES:
            candidate = payload
            if isinstance(payload, str) and '"preview"' in payload and '"coordinate_axes"' in payload:
                try:
                    candidate = json.loads(payload)
                except (ValueError, TypeError):
                    candidate = None
            if isinstance(candidate, dict) and "preview_text_coordinates" not in candidate:
                coordinates = _page_text_coordinates([{"pointer": "", "value": candidate}])
                if coordinates and _size(coordinates) <= 4096:
                    trial = {**candidate, "preview_text_coordinates": coordinates}
                    if _size(trial) <= _PAGE_BYTES:
                        return _encode(trial)
            return original
        compacted, _removed_bytes = _compact_redundant_range_views(payload)
        if _size(compacted) <= _PAGE_BYTES:
            # The canonical string is guaranteed to fit, so the recursive
            # call takes the inline branch once. Both inline routes therefore
            # share the same optional address aid and size guard.
            return self.encode_reply(_encode(compacted))
        return _encode(self.publish(compacted))
