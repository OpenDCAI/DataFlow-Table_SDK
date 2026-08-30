"""Observed workbook preservation checks outside typed write targets."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable
from zipfile import BadZipFile, ZipFile

from openpyxl import load_workbook
from openpyxl.utils.cell import range_boundaries
from pydantic import BaseModel, Field

from .evidence_policy import (
    EvidenceClaim,
    EvidencePhase,
    EvidenceSource,
    annotate_issue,
)
from .target_binding import TargetKind, TargetReference


class WorkbookArtifactDiffReport(BaseModel):
    schema_version: str = "dataflow.processing.workbook_artifact_diff.v1"
    applicable: bool
    valid: bool
    hard_issues: list[dict[str, Any]] = Field(default_factory=list)
    repair_issues: list[dict[str, Any]] = Field(default_factory=list)
    advisories: list[dict[str, Any]] = Field(default_factory=list)
    checked_cell_count: int = 0
    changed_outside_target_count: int = 0


@dataclass
class _WriteScope:
    global_workbook: bool = False
    sheets: set[str] = field(default_factory=set)
    ranges: dict[str, list[tuple[int, int, int, int]]] = field(default_factory=dict)
    unresolved_targets: list[str] = field(default_factory=list)

    def allows_sheet(self, sheet: str) -> bool:
        return self.global_workbook or sheet.casefold() in self.sheets

    def allows_cell(self, sheet: str, row: int, column: int) -> bool:
        if self.allows_sheet(sheet):
            return True
        return any(
            min_row <= row <= max_row and min_col <= column <= max_col
            for min_col, min_row, max_col, max_row in self.ranges.get(sheet.casefold(), [])
        )


def _split_range(target: TargetReference) -> tuple[str, str] | None:
    text = str(target.range or "").strip()
    sheet = str(target.sheet or "").strip()
    if "!" in text:
        raw_sheet, text = text.rsplit("!", 1)
        sheet = raw_sheet.strip("'").replace("''", "'")
    text = text.replace("$", "")
    if not sheet or not text:
        return None
    try:
        range_boundaries(text)
    except Exception:
        return None
    return sheet, text


def _write_scope(targets: Iterable[TargetReference]) -> _WriteScope:
    scope = _WriteScope()
    for target in targets:
        if not target.authorizes_write_scope:
            continue
        if target.kind is TargetKind.FILE and not target.sheet and not target.range:
            scope.global_workbook = True
            continue
        if target.kind is TargetKind.SHEET and target.sheet and not target.range:
            scope.sheets.add(target.sheet.casefold())
            continue
        parsed = _split_range(target)
        if parsed is None:
            scope.unresolved_targets.append(target.target_id)
            continue
        sheet, coordinate_range = parsed
        scope.ranges.setdefault(sheet.casefold(), []).append(
            range_boundaries(coordinate_range)
        )
    return scope


def _cell_fingerprint(cell: Any) -> tuple[Any, ...]:
    style = tuple(cell._style) if cell.has_style else ()
    hyperlink = cell.hyperlink.target if cell.hyperlink is not None else ""
    comment = (
        (cell.comment.text, cell.comment.author)
        if cell.comment is not None
        else ()
    )
    return (
        cell.value,
        cell.data_type,
        style,
        cell.number_format,
        hyperlink,
        comment,
    )


def _row_dimension_fingerprint(value: Any) -> tuple[Any, ...]:
    return (
        value.height,
        value.hidden,
        value.outlineLevel,
        value.collapsed,
        value.style_id,
    )


def _column_dimension_fingerprint(value: Any) -> tuple[Any, ...]:
    return (
        value.width,
        value.hidden,
        value.bestFit,
        value.outlineLevel,
        value.collapsed,
        value.style_id,
        value.min,
        value.max,
    )


def _layout_fingerprint(worksheet: Any) -> dict[str, Any]:
    return {
        "merged_ranges": sorted(str(item) for item in worksheet.merged_cells.ranges),
        "row_dimensions": {
            str(key): _row_dimension_fingerprint(value)
            for key, value in worksheet.row_dimensions.items()
            if value.has_style or value.height is not None or value.hidden or value.outlineLevel
        },
        "column_dimensions": {
            str(key): _column_dimension_fingerprint(value)
            for key, value in worksheet.column_dimensions.items()
            if value.has_style or value.width is not None or value.hidden or value.outlineLevel
        },
        "freeze_panes": str(worksheet.freeze_panes or ""),
        "auto_filter": str(worksheet.auto_filter.ref or ""),
        "tables": sorted((str(table.name), str(table.ref)) for table in worksheet.tables.values()),
        "data_validations": sorted(
            str(validation.sqref)
            for validation in worksheet.data_validations.dataValidation
        ),
        "chart_count": len(worksheet._charts),
        "image_count": len(worksheet._images),
    }


def _hard_issue(code: str, message: str, **details: Any) -> dict[str, Any]:
    return annotate_issue(
        {"code": code, "message": message, **details},
        EvidenceClaim(
            code=code,
            source=EvidenceSource.ARTIFACT_DIFF,
            phase=EvidencePhase.CANDIDATE_SELECTION,
            failed=True,
            directly_observed=True,
            safety_impact=True,
        ),
    )


def _critical_package_parts(path: Path) -> set[str]:
    prefixes = (
        "customXml/",
        "xl/activeX/",
        "xl/charts/",
        "xl/ctrlProps/",
        "xl/drawings/",
        "xl/embeddings/",
        "xl/externalLinks/",
        "xl/media/",
        "xl/pivotCache/",
        "xl/tables/",
    )
    exact = {
        "xl/connections.xml",
        "xl/vbaProject.bin",
        "xl/vbaProjectSignature.bin",
    }
    try:
        with ZipFile(path, "r") as archive:
            return {
                name
                for name in archive.namelist()
                if name in exact or name.startswith(prefixes)
            }
    except (BadZipFile, OSError):
        return set()


def review_workbook_artifact_diff(
    *,
    public_input: str | Path,
    candidate: str | Path,
    targets: Iterable[TargetReference],
) -> WorkbookArtifactDiffReport:
    """Verify that a bounded workbook edit did not mutate outside its write set."""

    scope = _write_scope(targets)
    if scope.global_workbook:
        return WorkbookArtifactDiffReport(
            applicable=False,
            valid=True,
            advisories=[
                {
                    "code": "global_workbook_target_declared",
                    "message": "The typed graph explicitly authorizes workbook-wide mutation.",
                }
            ],
        )
    if not scope.sheets and not scope.ranges:
        return WorkbookArtifactDiffReport(
            applicable=False,
            valid=True,
            repair_issues=(
                [
                    {
                        "code": "bounded_workbook_target_unresolved",
                        "runtime_disposition": "repair",
                        "target_ids": scope.unresolved_targets,
                        "message": "No cell-addressable or whole-sheet target can bound workbook preservation.",
                    }
                ]
                if scope.unresolved_targets
                else []
            ),
            advisories=(
                []
                if scope.unresolved_targets
                else [
                    {
                        "code": "no_authorized_workbook_target",
                        "message": "Workbook diff remains diagnostic because no typed write target was authorized.",
                    }
                ]
            ),
        )

    input_path = Path(public_input).resolve()
    candidate_path = Path(candidate).resolve()
    keep_vba = input_path.suffix.casefold() in {".xlsm", ".xltm"}
    source_book = load_workbook(input_path, data_only=False, keep_links=True, keep_vba=keep_vba)
    candidate_book = load_workbook(
        candidate_path,
        data_only=False,
        keep_links=True,
        keep_vba=candidate_path.suffix.casefold() in {".xlsm", ".xltm"},
    )
    hard: list[dict[str, Any]] = []
    checked_cells = 0
    changed_cells: list[str] = []
    layout_changes: list[str] = []
    try:
        source_parts = _critical_package_parts(input_path)
        candidate_parts = _critical_package_parts(candidate_path)
        removed_parts = sorted(source_parts - candidate_parts)
        added_parts = sorted(candidate_parts - source_parts)
        if removed_parts or added_parts:
            hard.append(
                _hard_issue(
                    "outside_target_package_parts_changed",
                    "Candidate workbook added or removed OOXML objects outside a bounded cell edit.",
                    removed_parts=removed_parts,
                    added_parts=added_parts,
                )
            )
        source_sheets = set(source_book.sheetnames)
        candidate_sheets = set(candidate_book.sheetnames)
        removed = sorted(
            sheet for sheet in source_sheets - candidate_sheets if not scope.allows_sheet(sheet)
        )
        added = sorted(
            sheet for sheet in candidate_sheets - source_sheets if not scope.allows_sheet(sheet)
        )
        if removed or added:
            hard.append(
                _hard_issue(
                    "outside_target_sheet_set_changed",
                    "Candidate workbook added or removed sheets outside the typed write set.",
                    removed_sheets=removed,
                    added_sheets=added,
                )
            )

        for sheet_name in sorted(source_sheets & candidate_sheets):
            if scope.allows_sheet(sheet_name):
                continue
            source_sheet = source_book[sheet_name]
            candidate_sheet = candidate_book[sheet_name]
            coordinates = set(source_sheet._cells) | set(candidate_sheet._cells)
            for row, column in coordinates:
                if scope.allows_cell(sheet_name, row, column):
                    continue
                checked_cells += 1
                if _cell_fingerprint(source_sheet.cell(row, column)) != _cell_fingerprint(
                    candidate_sheet.cell(row, column)
                ):
                    changed_cells.append(f"{sheet_name}!{source_sheet.cell(row, column).coordinate}")
            if _layout_fingerprint(source_sheet) != _layout_fingerprint(candidate_sheet):
                layout_changes.append(sheet_name)
        if changed_cells:
            hard.append(
                _hard_issue(
                    "outside_target_cells_changed",
                    "Candidate workbook changed cell values, formulas, comments, links, or styles outside the typed write set.",
                    changed_cell_count=len(changed_cells),
                    changed_cells=changed_cells[:100],
                )
            )
        if layout_changes:
            hard.append(
                _hard_issue(
                    "outside_target_layout_changed",
                    "Candidate workbook changed worksheet layout or objects outside the typed write set.",
                    changed_sheets=layout_changes,
                )
            )
    finally:
        source_book.close()
        candidate_book.close()

    return WorkbookArtifactDiffReport(
        applicable=True,
        valid=not hard,
        hard_issues=hard,
        advisories=(
            [
                {
                    "code": "unresolved_targets_ignored_for_authority",
                    "target_ids": scope.unresolved_targets,
                    "message": "Unresolved targets did not broaden the authorized write set.",
                }
            ]
            if scope.unresolved_targets
            else []
        ),
        checked_cell_count=checked_cells,
        changed_outside_target_count=len(changed_cells),
    )
