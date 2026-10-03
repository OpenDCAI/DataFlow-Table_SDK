"""Offline query-protocol normalization for context-lifecycle-r2.

The production query surface has historically accepted both ``sheet`` and
``sheets`` in different paths.  This module makes the boundary deterministic:
aliases are accepted for compatibility, but conflicting selectors are rejected
instead of guessed.  The returned request uses only the canonical ``sheets``
field.  It does not inspect a workbook and does not decide which ranges are
semantically relevant.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Mapping


class QueryNormalizationError(ValueError):
    """A query contains an ambiguous or invalid sheet selector."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class NormalizedQuery:
    """Canonical query plus compatibility information for offline auditing."""

    request: dict[str, Any]
    aliases_used: tuple[str, ...] = ()


_SHEET_ALIASES = ("sheet", "sheet_name", "sheet_names")


def _sheet_list(value: Any, *, field: str) -> list[str]:
    if isinstance(value, str):
        if value.strip():
            # Excel sheet names may legitimately begin/end with whitespace.
            # Strip is only a blank-input check; changing the name here can
            # silently select a different worksheet.
            return [value]
        raise QueryNormalizationError(
            "empty_sheet_selector", f"{field} must contain a non-empty sheet name"
        )
    if isinstance(value, (list, tuple)):
        names: list[str] = []
        for item in value:
            if not isinstance(item, str) or not item.strip():
                raise QueryNormalizationError(
                    "invalid_sheet_selector",
                    f"{field} must contain only non-empty strings",
                )
            names.append(item)
        if names:
            return names
    raise QueryNormalizationError(
        "invalid_sheet_selector", f"{field} must be a string or a non-empty list"
    )


def _normalize_selector_fields(
    payload: Mapping[str, Any], *, canonical_field: str, aliases: tuple[str, ...]
) -> tuple[dict[str, Any], tuple[str, ...]]:
    """Normalize one query object without interpreting its workbook meaning."""

    result = deepcopy(dict(payload))
    selectors: list[tuple[str, list[str]]] = []
    if canonical_field in payload:
        selectors.append(
            (canonical_field, _sheet_list(payload[canonical_field], field=canonical_field))
        )
    for alias in aliases:
        if alias in payload:
            selectors.append((alias, _sheet_list(payload[alias], field=alias)))
    if not selectors:
        return result, ()
    canonical = selectors[0][1]
    for _, values in selectors[1:]:
        if values != canonical:
            raise QueryNormalizationError(
                "conflicting_sheet_selectors",
                "sheet selectors disagree; use one canonical sheets list",
            )
    result[canonical_field] = list(canonical)
    for field, _ in selectors:
        if field != canonical_field:
            result.pop(field, None)
    return result, tuple(field for field, _ in selectors if field != canonical_field)


def normalize_query_request(request: Mapping[str, Any]) -> NormalizedQuery:
    """Return a deterministic request using the canonical ``sheets`` field.

    ``sheet``/``sheet_name``/``sheet_names`` are compatibility aliases only.
    If more than one selector is supplied, the normalized lists must match
    exactly; otherwise the caller receives an explicit error rather than a
    silently selected sheet.
    """

    if not isinstance(request, Mapping):
        raise QueryNormalizationError("invalid_query", "query must be an object")

    normalized, aliases = _normalize_selector_fields(
        request, canonical_field="sheets", aliases=_SHEET_ALIASES
    )
    if normalized.get("kind") == "search" and "pattern" in normalized:
        # A literal search term has the same semantics under either spelling.
        # Never infer regexp semantics from the spelling "pattern".
        value = normalized["pattern"]
        if not isinstance(value, str) or not value:
            raise QueryNormalizationError("invalid_search_term", "pattern must be a non-empty string")
        if "queries" in normalized and normalized["queries"] != [value]:
            raise QueryNormalizationError("conflicting_search_terms", "pattern and queries disagree")
        normalized["queries"] = [value]
        normalized.pop("pattern")
        aliases += ("pattern",)

    # ``inspect_table`` embeds requests with different historical contracts:
    # search uses a list (``sheets``), while range reads use one ``sheet``.
    # Only normalize search selectors here; changing a range selector's shape
    # would be a new ABI rather than compatibility normalization.
    nested = normalized.get("requests")
    if isinstance(nested, list):
        normalized_nested: list[Any] = []
        for index, item in enumerate(nested):
            if not isinstance(item, Mapping):
                raise QueryNormalizationError(
                    "invalid_nested_request",
                    f"requests[{index}] must be an object",
                )
            if str(item.get("kind") or "").strip().casefold() == "search":
                item, nested_aliases = _normalize_selector_fields(
                    item, canonical_field="sheets", aliases=("sheet", "sheet_name", "sheet_names")
                )
                aliases = aliases + tuple(f"requests[{index}].{x}" for x in nested_aliases)
            normalized_nested.append(item)
        normalized["requests"] = normalized_nested
    elif nested is not None:
        raise QueryNormalizationError("invalid_nested_request", "requests must be a list")

    return NormalizedQuery(normalized, aliases)
