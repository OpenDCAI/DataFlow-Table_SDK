"""Typed target references with evidence-bounded authority."""

from __future__ import annotations

from enum import Enum
from typing import Iterable

from openpyxl.utils.cell import range_boundaries
from pydantic import BaseModel, Field, model_validator

from .evidence_policy import EvidenceSource


class BindingState(str, Enum):
    EXPLICIT = "explicit"
    CONFIRMED = "confirmed"
    CANDIDATE = "candidate"
    UNRESOLVED = "unresolved"


class TargetKind(str, Enum):
    FILE = "file"
    TABLE = "table"
    SHEET = "sheet"
    RANGE = "range"
    COLUMN = "column"
    ROWSET = "rowset"
    CHART = "chart"
    CUSTOM = "custom"


class TargetReference(BaseModel):
    """A target named by the task, workbook, or model.

    `explicit` means a literal public quote names the target. `confirmed`
    means workbook/table inspection found the entity. Candidate and unresolved
    targets can guide generation but never define a hard write set.
    """

    target_id: str
    kind: TargetKind = TargetKind.CUSTOM
    file: str = ""
    sheet: str = ""
    range: str = ""
    columns: list[str] = Field(default_factory=list)
    name: str = ""
    state: BindingState = BindingState.UNRESOLVED
    evidence_source: EvidenceSource = EvidenceSource.MODEL_GROUNDED_PROPOSAL
    public_quote: str = ""
    schema_entity: str = ""

    @model_validator(mode="after")
    def _validate_identity(self) -> "TargetReference":
        if not self.target_id.strip():
            raise ValueError("target_id must be non-empty")
        if not any(
            (
                self.file.strip(),
                self.sheet.strip(),
                self.range.strip(),
                self.name.strip(),
                self.schema_entity.strip(),
                self.columns,
            )
        ):
            raise ValueError("target reference must name at least one entity")
        return self

    @property
    def authorizes_write_scope(self) -> bool:
        # A model proposal cannot authorize itself merely by pointing at an
        # entity that exists. Only a target literally named by public text is
        # bounded authority; schema observation proves existence, not consent.
        return (
            self.state is BindingState.EXPLICIT
            and self.evidence_source is EvidenceSource.EXPLICIT_PUBLIC_TEXT
        )


class TargetBindingIssue(BaseModel):
    code: str
    target_id: str
    message: str
    repairable: bool = True


class TargetBindingResult(BaseModel):
    target: TargetReference
    issues: list[TargetBindingIssue] = Field(default_factory=list)

    @property
    def authorizes_write_scope(self) -> bool:
        return self.target.authorizes_write_scope and not self.issues


def _normalized_entities(entities: Iterable[str]) -> set[str]:
    return {str(item).strip().casefold() for item in entities if str(item).strip()}


def _sheet_range(value: str) -> tuple[str, tuple[int, int, int, int]] | None:
    text = str(value or "").strip().replace("$", "")
    if "!" not in text:
        return None
    sheet, coordinate_range = text.rsplit("!", 1)
    sheet = sheet.strip().strip("'").replace("''", "'").casefold()
    if not sheet or not coordinate_range:
        return None
    if ":" not in coordinate_range:
        coordinate_range = f"{coordinate_range}:{coordinate_range}"
    try:
        bounds = range_boundaries(coordinate_range.upper())
    except (TypeError, ValueError):
        return None
    return sheet, bounds


def _range_is_observed(target: TargetReference, known_entities: set[str]) -> bool:
    coordinate_range = target.range.strip()
    if not coordinate_range:
        return False
    qualified = coordinate_range
    if "!" not in qualified and target.sheet.strip():
        qualified = f"{target.sheet.strip()}!{qualified}"
    target_range = _sheet_range(qualified)
    if target_range is None:
        return qualified.casefold() in known_entities
    target_sheet, (target_min_col, target_min_row, target_max_col, target_max_row) = target_range
    for entity in known_entities:
        observed = _sheet_range(entity)
        if observed is None:
            continue
        observed_sheet, (min_col, min_row, max_col, max_row) = observed
        if observed_sheet != target_sheet:
            continue
        if (
            min_col <= target_min_col <= target_max_col <= max_col
            and min_row <= target_min_row <= target_max_row <= max_row
        ):
            return True
    return False


def _target_is_observed(target: TargetReference, known_entities: set[str]) -> bool:
    if target.kind is TargetKind.RANGE:
        return _range_is_observed(target, known_entities) or (
            bool(target.schema_entity.strip())
            and target.schema_entity.strip().casefold() in known_entities
        )
    candidates = {
        target.schema_entity,
        target.name,
        target.file,
        target.sheet,
    }
    return any(str(item).strip().casefold() in known_entities for item in candidates if str(item).strip())


def _quote_names_target(target: TargetReference, quote: str) -> bool:
    normalized_quote = str(quote or "").strip().replace("$", "").casefold()
    if not normalized_quote:
        return False
    identities = {
        target.file,
        target.sheet,
        target.range,
        target.name,
        target.schema_entity,
    }
    if target.sheet.strip() and target.range.strip() and "!" not in target.range:
        identities.add(f"{target.sheet}!{target.range}")
    for identity in identities:
        normalized = str(identity or "").strip().replace("$", "").casefold()
        if normalized and normalized in normalized_quote:
            return True
    return any(
        str(column).strip().casefold() in normalized_quote
        for column in target.columns
        if str(column).strip()
    )


def resolve_target_binding(
    target: TargetReference,
    *,
    public_task: str,
    workbook_entities: Iterable[str] = (),
) -> TargetBindingResult:
    """Validate a binding without inferring semantics from task keywords."""

    issues: list[TargetBindingIssue] = []
    resolved = target.model_copy(deep=True)
    public_text = str(public_task or "")
    known_entities = _normalized_entities(workbook_entities)

    if resolved.state is BindingState.EXPLICIT:
        quote = resolved.public_quote.strip()
        if not quote or quote not in public_text:
            issues.append(
                TargetBindingIssue(
                    code="explicit_target_quote_not_found",
                    target_id=resolved.target_id,
                    message="Explicit target binding requires an exact excerpt from the public task.",
                )
            )
            resolved.state = BindingState.CANDIDATE
            resolved.evidence_source = EvidenceSource.MODEL_GROUNDED_PROPOSAL
        elif not _quote_names_target(resolved, quote):
            issues.append(
                TargetBindingIssue(
                    code="explicit_target_quote_does_not_name_target",
                    target_id=resolved.target_id,
                    message=(
                        "The quoted public text does not literally name the proposed target; "
                        "the target remains a model proposal."
                    ),
                )
            )
            resolved.state = BindingState.CANDIDATE
            resolved.evidence_source = EvidenceSource.MODEL_GROUNDED_PROPOSAL
        else:
            resolved.evidence_source = EvidenceSource.EXPLICIT_PUBLIC_TEXT

    elif resolved.state is BindingState.CONFIRMED:
        if not _target_is_observed(resolved, known_entities):
            issues.append(
                TargetBindingIssue(
                    code="confirmed_target_missing_from_schema",
                    target_id=resolved.target_id,
                    message="Confirmed target binding is absent from inspected workbook/table entities.",
                )
            )
            resolved.state = BindingState.CANDIDATE
            resolved.evidence_source = EvidenceSource.MODEL_GROUNDED_PROPOSAL
        else:
            resolved.evidence_source = EvidenceSource.WORKBOOK_SCHEMA

    return TargetBindingResult(target=resolved, issues=issues)
