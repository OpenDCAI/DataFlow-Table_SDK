"""Fair first-page planning for batched observations.

The old failure mode was not missing data: a large first range occupied the
first page and later requested ranges were left only in a continuation.  This
pure planner guarantees that every requested range gets a compact first-page
entry.  Detailed facts remain in per-range continuations and are never copied
into the first page merely to make the page look complete.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import json
from typing import Any, Mapping, Sequence


class FairPageBudgetError(ValueError):
    """The configured page is too small even for one entry per request."""


@dataclass(frozen=True)
class FairPagePlan:
    first_page: dict[str, Any]
    continuations: dict[str, dict[str, Any]]


def _size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def _identifier(item: Mapping[str, Any], index: int) -> str:
    value = item.get("request_id")
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"observation request {index} is missing request_id")
    return value.strip()


def _minimal_entry(item: Mapping[str, Any], request_id: str) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "request_id": request_id,
        "status": "head_available",
    }
    for key in ("sheet", "range", "label"):
        if item.get(key) is not None:
            entry[key] = deepcopy(item[key])
    if item.get("continuation") is not None:
        entry["continuation"] = str(item["continuation"])
    return entry


def _compact_entry(
    item: Mapping[str, Any], request_id: str, *, max_chars: int
) -> dict[str, Any]:
    """Keep a bounded compact fact without moving detailed facts into page one."""

    entry = _minimal_entry(item, request_id)
    compact = item.get("compact")
    if compact is None:
        return entry
    candidate = deepcopy(entry)
    candidate["facts"] = deepcopy(compact)
    if _size(candidate) <= max_chars:
        return candidate

    # A compact summary is allowed to be truncated, but it must remain a valid
    # object and retain its continuation.  Do not select arbitrary cell facts
    # based on semantics here; the reader owns the compact projection.
    candidate.pop("facts", None)
    candidate["facts"] = {
        "available": True,
        "head_truncated": True,
    }
    return candidate


def plan_fair_first_page(
    requests: Sequence[Mapping[str, Any]], *, max_chars: int = 16_000
) -> FairPagePlan:
    """Plan a first page with one compact entry for every requested range.

    ``detail`` is always placed in ``continuations``.  If the page budget is
    too small for the minimal envelopes, an explicit error is raised rather
    than silently dropping a requested range.
    """

    if max_chars < 256:
        raise FairPageBudgetError("max_chars must leave room for request envelopes")
    items = list(requests)
    identifiers: list[str] = []
    for index, item in enumerate(items):
        if not isinstance(item, Mapping):
            raise TypeError(f"observation request {index} must be an object")
        request_id = _identifier(item, index)
        if request_id in identifiers:
            raise ValueError(f"duplicate request_id: {request_id}")
        identifiers.append(request_id)

    base_entries = [
        _minimal_entry(item, request_id)
        for item, request_id in zip(items, identifiers)
    ]
    base_page = {
        "schema_version": "tableflow.processing.fair_first_page.v1",
        "items": base_entries,
        "fairness": {
            "requested_count": len(items),
            "represented_count": len(items),
            "details_in_continuations": True,
        },
    }
    if _size(base_page) > max_chars:
        raise FairPageBudgetError(
            "page budget cannot represent every requested range; increase max_chars"
        )

    if not items:
        return FairPagePlan(base_page, {})

    # Give each range an equal compact-summary budget.  If all summaries fit,
    # they are preserved exactly; otherwise each still gets a visible bounded
    # entry and can be continued independently.
    budget_per_item = max(128, max_chars // len(items))
    entries = [
        _compact_entry(item, request_id, max_chars=budget_per_item)
        for item, request_id in zip(items, identifiers)
    ]
    page = {
        "schema_version": "tableflow.processing.fair_first_page.v1",
        "items": entries,
        "fairness": {
            "requested_count": len(items),
            "represented_count": len(items),
            "details_in_continuations": True,
        },
    }
    if _size(page) > max_chars:
        # The minimum page fit was checked above.  Fall back to envelopes for
        # every item; never let the first large range starve later requests.
        page["items"] = base_entries
        if _size(page) > max_chars:
            raise FairPageBudgetError("fair first-page envelopes exceed max_chars")

    continuations: dict[str, dict[str, Any]] = {}
    for item, request_id in zip(items, identifiers):
        if "detail" in item:
            continuations[request_id] = {
                "request_id": request_id,
                "complete": bool(item.get("complete", True)),
                "detail": deepcopy(item.get("detail")),
            }
    return FairPagePlan(page, continuations)

