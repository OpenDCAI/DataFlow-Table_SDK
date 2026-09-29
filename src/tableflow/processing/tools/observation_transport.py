"""Lossless paging at the MCP boundary, independent of workbook semantics.

Small replies keep their public ABI. Large replies are immutable JSON snapshots,
served as whole JSON-pointer records below the host's tool-result spill limit.
Reading a page never invokes Excel, a query, a candidate, or a model request.
"""
from __future__ import annotations

import json
import re
import threading
from collections import Counter, deque
from copy import deepcopy
from pathlib import Path
from typing import Any, Iterator

from openpyxl.utils import get_column_letter
from openpyxl.utils.cell import range_boundaries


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


class ObservationTransport:
    """One store per runtime; durable under the existing private probe root."""

    def __init__(self, directory: Path | None = None):
        self.directory = directory
        self._snapshots: dict[str, str] = {}
        self._warnings: dict[str, str] = {}
        self._delivery_modes: dict[str, str | None] = {}
        self._request_cursors: dict[str, _RequestFactCursor] = {}
        self._next_id = 1
        self._lock = threading.Lock()

    def publish(self, payload: Any) -> dict[str, Any]:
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
        return self.read(identity)

    def read(self, observation_id: str, *, pointer: str = "", offset: int = 0) -> dict[str, Any]:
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
        page_bytes = _size(page)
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
            nonlocal page_bytes, found
            found = max(found, index + 1)
            record, block = pair
            block_id = block.get("id") if isinstance(block, dict) else None
            if block_id:
                record = {**record, "block_id": block_id}
            new_block = block if block_id and block_id not in used_blocks else None
            # Compact JSON adds exactly one comma between records. Do not
            # repeatedly serialize all records already accepted on this page.
            trial_bytes = (
                page_bytes + _size(record) + bool(page["records"])
                + (_size(block) + bool(used_blocks) if new_block is not None else 0)
            )
            if trial_bytes > _PAGE_BYTES - 512:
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
        if _size(page) > _PAGE_BYTES:
            raise ValueError("observation page exceeds budget")
        # Append only AFTER the page and continuation are fixed. If the full
        # aid does not fit, omit it wholesale; never truncate source facts or
        # trade a further page/model call for the redundant index.
        coordinates = _page_text_coordinates(page["records"])
        if coordinates and _size(coordinates) <= 4096:
            trial = {**page, "preview_text_coordinates": coordinates}
            if _size(trial) <= _PAGE_BYTES:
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
