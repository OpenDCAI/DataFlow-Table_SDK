"""Version-bound workbook state contracts used by read-only object queries.

The state layer is deliberately factual.  It describes what the saved OOXML
workbook contains (or what the reader cannot inspect); it never decides which
object is the business target or whether a change is correct.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal


StateStatus = Literal["observed", "absent", "unsupported", "unavailable", "truncated", "partial"]


@dataclass(frozen=True)
class WorkbookReadRequest:
    """A bounded, version-scoped object read request."""

    kind: str = "directory"
    sheet: str = ""
    object_id: str = ""
    object_name: str = ""
    fields: tuple[str, ...] = field(default_factory=tuple)
    offset: int = 0
    limit: int = 20
    property_offset: int = 0
    property_limit: int = 20

    def bounded(self) -> "WorkbookReadRequest":
        return WorkbookReadRequest(
            kind=str(self.kind or "directory").strip().casefold() or "directory",
            # Sheet and object names are Excel identities.  Do not trim them:
            # a trailing/leading space can distinguish two real objects.
            sheet=str(self.sheet or ""),
            object_id=str(self.object_id or ""),
            object_name=str(self.object_name or ""),
            fields=tuple(
                dict.fromkeys(
                    str(value).strip()
                    for value in self.fields
                    if str(value).strip()
                )
            )[:50],
            offset=max(0, min(int(self.offset), 100_000)),
            limit=max(1, min(int(self.limit), 50)),
            property_offset=max(0, min(int(self.property_offset), 100_000)),
            property_limit=max(1, min(int(self.property_limit), 100)),
        )


@dataclass(frozen=True)
class WorkbookState:
    """A bounded observation envelope independent of operation events."""

    status: StateStatus
    source: str
    version_bound_to: str
    kind: str
    objects: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    total_count: int = 0
    next_offset: int | None = None
    supported_kinds: tuple[str, ...] = field(default_factory=tuple)
    supported_fields: tuple[str, ...] = field(default_factory=tuple)
    message: str = ""
    # When a name selector matches more than one object, callers need the
    # exact identities to disambiguate.  This is deliberately a bounded,
    # factual projection; it is never a guessed business target.
    candidate_identities: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    fields_unavailable: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "schema_version": "dataflow.processing.workbook_state.v1",
            "status": self.status,
            "source": self.source,
            "version_bound_to": self.version_bound_to,
            "kind": self.kind,
            "objects": [dict(item) for item in self.objects],
            "total_count": self.total_count,
            "truncated": self.status == "truncated",
            "read_complete": self.status == "observed" and not self.fields_unavailable,
            "supported_kinds": list(self.supported_kinds),
            "supported_fields": list(self.supported_fields),
        }
        if self.next_offset is not None:
            result["next_offset"] = self.next_offset
        if self.message:
            result["message"] = self.message
        if self.candidate_identities:
            result["candidate_identities"] = [
                dict(item) for item in self.candidate_identities
            ]
        if self.fields_unavailable:
            result["fields_unavailable"] = list(self.fields_unavailable)
        return result


@dataclass(frozen=True)
class StateDelta:
    """Difference between two observed states; unread is not unchanged."""

    changed: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    unknown: tuple[dict[str, Any], ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": "dataflow.processing.workbook_state_delta.v1",
            "changed": [dict(item) for item in self.changed],
            "unknown": [dict(item) for item in self.unknown],
            "authority": "observed_fields_only; unknown_is_not_unchanged",
        }


SUPPORTED_OBJECT_KINDS = (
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
)
