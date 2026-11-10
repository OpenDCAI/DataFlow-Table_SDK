"""Shared validation for live and saved workbook observations.

The observation protocol is deliberately about *facts requested by the
caller*, not about deciding whether a workbook is correct.  Both the live
Excel worker and the saved-candidate tools use this module so that an item
means the same thing at either boundary.
"""

from __future__ import annotations

import re
from typing import Any

from openpyxl.utils import get_column_letter
from openpyxl.utils.cell import range_boundaries


OBSERVATION_SCHEMA_VERSION = "tableflow.processing.observation.v1"
OBSERVATION_KINDS = frozenset({"cells", "ranges", "objects"})
OBSERVATION_FIELDS = frozenset(
    {
        "value",
        "formula",
        "calculation",
        "format",
        "style",
        "context",
        "dependencies",
        "reference_facts",
    }
)
OBSERVABLE_OBJECT_KINDS = frozenset(
    {
        "directory",
        "workbook",
        "sheet",
        "layout",
        "filter",
        "chart",
        "pivot",
        "conditional_formatting",
        "table",
        "validation",
        "name",
    }
)

# Cell readers expose number_format inside the existing format group. Accept
# its familiar property name without creating a second projection contract.
# Object-property projections have their own validator and are not rewritten.
OBSERVATION_FIELD_ALIASES = {"number_format": "format"}


def normalize_observation_fields(
    raw_fields: Any,
    *,
    default: tuple[str, ...] | None = None,
) -> tuple[list[str] | None, str | None]:
    """Normalize cell/range field groups, including documented aliases."""

    if raw_fields is None:
        return (list(default) if default is not None else None), None
    if not isinstance(raw_fields, list):
        return None, "fields must be an array of field groups"
    if not raw_fields:
        return None, (
            "fields must contain at least one of: "
            + ", ".join(sorted(OBSERVATION_FIELDS))
        )
    if len(raw_fields) > len(OBSERVATION_FIELDS):
        return None, "fields contains too many entries"
    normalized: list[str] = []
    for raw in raw_fields:
        field = str(raw or "").strip().casefold()
        field = OBSERVATION_FIELD_ALIASES.get(field, field)
        if field not in OBSERVATION_FIELDS:
            return None, (
                f"invalid field {raw!r}; allowed fields: "
                + ", ".join(sorted(OBSERVATION_FIELDS))
            )
        if field not in normalized:
            normalized.append(field)
    return normalized, None


def normalize_single_cell_address(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    raw = value.strip().replace("$", "")
    if not raw or "!" in raw:
        return None
    try:
        min_col, min_row, max_col, max_row = range_boundaries(raw)
    except (TypeError, ValueError):
        return None
    if (
        not all(isinstance(item, int) for item in (min_col, min_row, max_col, max_row))
        or not 1 <= min_col <= max_col <= 16_384
        or not 1 <= min_row <= max_row <= 1_048_576
        or min_col != max_col
        or min_row != max_row
    ):
        return None
    return f"{get_column_letter(min_col)}{min_row}"


def unqualify_address(value: Any, sheet: str) -> Any:
    """Accept an explicit matching worksheet qualifier, never infer a target."""
    if not isinstance(value, str) or "!" not in value:
        return value
    qualifier, address = value.strip().rsplit("!", 1)
    if qualifier.startswith("'") and qualifier.endswith("'"):
        qualifier = qualifier[1:-1].replace("''", "'")
    if "[" in qualifier or "]" in qualifier or qualifier.casefold() != str(sheet).casefold():
        raise ValueError(f"Address {value!r} conflicts with sheet {sheet!r}; use an address in that sheet")
    if normalize_finite_range(address) is None:
        raise ValueError(f"Expected a finite A1 cell/rectangle, received {value!r}")
    return address


def normalize_finite_range(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    raw = value.strip().replace("$", "")
    if not re.fullmatch(r"[A-Za-z]{1,3}\d+(?::[A-Za-z]{1,3}\d+)?", raw):
        return None
    try:
        min_col, min_row, max_col, max_row = range_boundaries(raw)
    except (TypeError, ValueError):
        return None
    if (
        not all(isinstance(item, int) for item in (min_col, min_row, max_col, max_row))
        or not 1 <= min_col <= max_col <= 16_384
        or not 1 <= min_row <= max_row <= 1_048_576
    ):
        return None
    start = f"{get_column_letter(min_col)}{min_row}"
    end = f"{get_column_letter(max_col)}{max_row}"
    return start if start == end else f"{start}:{end}"


def normalize_observe_requests(
    raw_requests: Any,
    *,
    max_requests: int = 8,
    max_cells: int = 20,
    default_fields: tuple[str, ...] = ("value", "formula", "calculation", "format"),
) -> tuple[list[dict[str, Any]] | None, str | None]:
    """Validate an optional batch of observation requests without I/O.

    Invalid items remain in the returned list with their ``request_index`` so
    callers can report a partial observation without dropping valid siblings.
    A malformed top-level container is rejected before execution.
    """

    if raw_requests is None:
        return [], None
    if isinstance(raw_requests, dict):
        raw_requests = [raw_requests]
    if not isinstance(raw_requests, list):
        return None, "observe must be an array of cells, ranges, or objects requests"
    # The explicit per-range shape used by standalone queries is equivalent
    # to a batch of same-sheet requests. Do not infer missing sheet names.
    expanded = []
    for raw in raw_requests:
        if isinstance(raw, dict) and raw.get("kind") in {"cells", "ranges"}:
            key = raw['kind']
            singular = 'cell' if key == 'cells' else 'range'
            raw = dict(raw)
            if singular in raw and key not in raw:
                raw[key] = [raw.pop(singular)]
            entries = raw.get(key)
            if isinstance(entries, list) and entries and all(isinstance(e, dict) for e in entries):
                for entry_index, entry in enumerate(entries):
                    common = {k: v for k, v in raw.items() if k != key}
                    conflict = any(k in common and common[k] != v for k, v in entry.items() if k != singular)
                    if conflict or singular not in entry:
                        # Retain the item for a per-request diagnostic rather
                        # than allowing the nested address to be interpreted
                        # against the batch sheet.  The private marker is
                        # consumed below and never reaches a backend call.
                        reason = (
                            f"{key}[{entry_index}] conflicts with batch fields"
                            if conflict
                            else f"{key}[{entry_index}] is missing {singular}"
                        )
                        expanded.append({**raw, "_normalization_error": reason})
                        continue
                    expanded.append({**common, **{k: v for k, v in entry.items() if k != singular}, key: [entry[singular]]})
                continue
        expanded.append(raw)
    raw_requests = expanded
    if len(raw_requests) > max_requests:
        return None, f"observe supports at most {max_requests} requests"

    normalized: list[dict[str, Any]] = []
    # These options are part of the historical readers as well as the unified
    # vocabulary.  Keep them in the shared normalizer so an input query and an
    # execute-time observation cannot silently disagree, but scope legacy
    # flags to the kind that actually consumes them.
    common_keys = {"kind", "sheet", "artifact_name", "fields"}
    for index, raw in enumerate(raw_requests):
        if not isinstance(raw, dict):
            normalized.append(
                {
                    "request_index": index,
                    "kind": "",
                    "status": "invalid_request",
                    "reason": "request must be an object",
                }
            )
            continue
        raw_kind = raw.get("kind")
        if not isinstance(raw_kind, str):
            normalized.append(
                {
                    "request_index": index,
                    "kind": "",
                    "status": "invalid_request",
                    "reason": "kind must be a string",
                }
            )
            continue
        kind = raw_kind.strip().casefold()
        item: dict[str, Any] = {"request_index": index, "kind": kind}
        normalization_error = raw.get("_normalization_error")
        if isinstance(normalization_error, str) and normalization_error:
            item.update({"status": "invalid_request", "reason": normalization_error})
            normalized.append(item)
            continue
        if raw.get("artifact_name") not in (None, ""):
            if not isinstance(raw.get("artifact_name"), str) or not raw.get("artifact_name").strip():
                item.update(
                    {
                        "status": "invalid_request",
                        "reason": "artifact_name must be a non-empty string",
                    }
                )
                normalized.append(item)
                continue
            item["artifact_name"] = raw["artifact_name"]
        if kind not in OBSERVATION_KINDS:
            item.update(
                {
                    "status": "invalid_request",
                    "reason": "kind must be cells, ranges, or objects",
                }
            )
            normalized.append(item)
            continue
        kind_keys = (
            {"cells"}
            if kind == "cells"
            else {"ranges"}
            if kind == "ranges"
            else {"object_kind", "object_id", "object_name"}
        )
        allowed_common = set(common_keys)
        if kind == "cells":
            allowed_common.update(
                {"context_radius", "include_dependencies", "include_reference_facts"}
            )
        elif kind == "ranges":
            allowed_common.add("include_cell_facts")
        unknown = set(raw) - allowed_common - kind_keys
        if unknown:
            item.update(
                {
                    "status": "invalid_request",
                    "reason": "unknown request field(s): " + ", ".join(sorted(map(str, unknown))),
                }
            )
            normalized.append(item)
            continue
        if kind in {"cells", "ranges"}:
            fields, fields_error = normalize_observation_fields(
                raw.get("fields") if "fields" in raw else None,
                default=default_fields,
            )
            if fields_error:
                item.update({"status": "invalid_request", "reason": fields_error})
                normalized.append(item)
                continue
            if fields is not None:
                item["fields"] = fields
            if kind == "cells":
                context_radius = raw.get("context_radius", 1)
                if type(context_radius) is not int or not 0 <= context_radius <= 2:
                    item.update(
                        {
                            "status": "invalid_request",
                            "reason": "context_radius must be an integer between 0 and 2",
                        }
                    )
                    normalized.append(item)
                    continue
                item["context_radius"] = context_radius
                for flag in ("include_dependencies", "include_reference_facts"):
                    value = raw.get(flag, False)
                    if type(value) is not bool:
                        item.update(
                            {
                                "status": "invalid_request",
                                "reason": f"{flag} must be a JSON boolean",
                            }
                        )
                        normalized.append(item)
                        break
                    item[flag] = value
                else:
                    pass
                if item.get("status") == "invalid_request":
                    continue
            else:
                if "include_cell_facts" in raw:
                    value = raw.get("include_cell_facts")
                    if type(value) is not bool:
                        item.update(
                            {
                                "status": "invalid_request",
                                "reason": "include_cell_facts must be a JSON boolean",
                            }
                        )
                        normalized.append(item)
                        continue
                    item["include_cell_facts"] = value
            sheet = raw.get("sheet")
            if not isinstance(sheet, str) or not sheet.strip():
                item.update({"status": "invalid_request", "reason": "sheet is required"})
                normalized.append(item)
                continue
            item["sheet"] = sheet
            key = "cells" if kind == "cells" else "ranges"
            values = raw.get(key)
            maximum = max_cells if kind == "cells" else 8
            if not isinstance(values, list) or not (1 <= len(values) <= maximum):
                item.update(
                    {
                        "status": "invalid_request",
                        "reason": f"{key} must contain between 1 and {maximum} entries",
                    }
                )
                normalized.append(item)
                continue
            canonical: list[str] = []
            invalid_value = None
            for value in values:
                try:
                    value = unqualify_address(value, sheet)
                except ValueError:
                    invalid_value = value
                    break
                address = (
                    normalize_single_cell_address(value)
                    if kind == "cells"
                    else normalize_finite_range(value)
                )
                if address is None:
                    invalid_value = value
                    break
                if address not in canonical:
                    canonical.append(address)
            if invalid_value is not None or not canonical:
                item.update(
                    {
                        "status": "invalid_request",
                        "reason": f"invalid finite A1 {key[:-1] if key.endswith('s') else key}: {invalid_value!r}",
                    }
                )
                normalized.append(item)
                continue
            item[key] = canonical
        else:
            # An unqualified objects request means the catalog, not an
            # arbitrary object type. Named/id lookups still require a kind.
            object_kind = raw.get("object_kind", "directory")
            if "object_kind" not in raw and (raw.get("object_id") or raw.get("object_name")):
                item.update({"status": "invalid_request", "reason": "object_kind is required for an object_id/object_name lookup"})
                normalized.append(item)
                continue
            if not isinstance(object_kind, str):
                item.update({"status": "invalid_request", "reason": "object_kind must be a string"})
                normalized.append(item)
                continue
            object_kind = object_kind.strip().casefold()
            if object_kind not in OBSERVABLE_OBJECT_KINDS:
                item.update(
                    {
                        "status": "invalid_request",
                        "reason": "object_kind must be one of: " + ", ".join(sorted(OBSERVABLE_OBJECT_KINDS)),
                    }
                )
                normalized.append(item)
                continue
            item["object_kind"] = object_kind
            for key in ("sheet", "object_id", "object_name"):
                if raw.get(key) not in (None, ""):
                    if not isinstance(raw.get(key), str) or not raw[key].strip():
                        item.update(
                            {
                                "status": "invalid_request",
                                "reason": f"{key} must be a non-empty string",
                            }
                        )
                        normalized.append(item)
                        break
                    item[key] = raw[key]
            else:
                object_fields = raw.get("fields")
                if object_fields is not None:
                    if not isinstance(object_fields, list) or len(object_fields) > 50 or any(
                        not isinstance(field, str) or not field.strip() for field in object_fields
                    ):
                        item.update(
                            {
                                "status": "invalid_request",
                                "reason": "objects.fields must contain up to 50 non-empty strings",
                            }
                        )
                        normalized.append(item)
                        continue
                    item["fields"] = list(dict.fromkeys(field.strip() for field in object_fields))
                if item.get("object_id") and item.get("object_name"):
                    # The backend must verify they identify the same object;
                    # retaining both values is intentional.
                    item["identity_check"] = "both"
                item["status"] = "pending"
                normalized.append(item)
                continue
            continue
        item["status"] = "pending"
        normalized.append(item)
    return normalized, None
