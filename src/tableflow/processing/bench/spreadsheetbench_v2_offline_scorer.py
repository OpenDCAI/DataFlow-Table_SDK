from __future__ import annotations

import math
import re
import time
from hashlib import sha256
from pathlib import Path
from typing import Any, Iterable

import openpyxl
from openpyxl.utils.cell import column_index_from_string, range_boundaries

from processing_sdk_cc.internal.bench.spreadsheetbench_v2_adapter import (
    SpreadsheetBenchV2LayoutError,
    build_spreadsheetbench_v2_manifest,
)


SCORABLE_SUITES = frozenset({"Debugging", "Financial_Model", "Template"})
UNSCORED_VISUALIZATION_REASON = "no trusted official Visualization evaluator is available for offline execution"


def public_task_id(suite: str, source_id: str) -> str:
    """Return an opaque runtime id without exposing suite or source identity."""

    identity = f"{suite}\0{source_id}".encode("utf-8")
    return f"task-{sha256(identity).hexdigest()[:32]}"


def _workbook_candidates(output_files: Iterable[str]) -> list[Path]:
    candidates: list[Path] = []
    seen: set[Path] = set()
    for raw_path in output_files:
        path = Path(raw_path)
        if path.suffix.lower() not in {".xlsx", ".xlsm"} or not path.is_file():
            continue
        resolved = path.resolve()
        if resolved not in seen:
            seen.add(resolved)
            candidates.append(resolved)
    return candidates


def _split_answer_position(answer_position: str) -> list[str]:
    parts: list[str] = []
    buffer: list[str] = []
    in_quote = False
    for character in answer_position:
        if character == "'":
            in_quote = not in_quote
            buffer.append(character)
        elif character == "," and not in_quote:
            part = "".join(buffer).strip()
            if part:
                parts.append(part)
            buffer = []
        else:
            buffer.append(character)
    part = "".join(buffer).strip()
    if part:
        parts.append(part)
    return parts


def _answer_ranges(answer_position: str, sheet_names: list[str]) -> list[tuple[str, str]]:
    """Parse the documented answer_position variants without importing an evaluator."""

    found: list[tuple[int, str, str]] = []
    for sheet_name in sorted(sheet_names, key=len, reverse=True):
        pattern = re.compile(
            r"'?"
            + re.escape(sheet_name)
            + r"'?\s*!\s*'?(?P<range>\$?[A-Z]{1,3}\$?\d*(?::\$?[A-Z]{1,3}\$?\d*)?)'?",
            flags=re.IGNORECASE,
        )
        for match in pattern.finditer(answer_position):
            found.append((match.start(), sheet_name, match.group("range").replace("$", "")))
    if found:
        ranges: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for _, sheet_name, cell_range in sorted(found):
            item = (sheet_name, cell_range)
            if item not in seen:
                seen.add(item)
                ranges.append(item)
        return ranges

    default_sheet = sheet_names[0] if sheet_names else ""
    ranges = []
    for part in _split_answer_position(answer_position):
        if "!" in part:
            sheet_name, cell_range = part.split("!", 1)
            sheet_name = sheet_name.strip().strip("'")
        else:
            sheet_name, cell_range = default_sheet, part
        cell_range = cell_range.strip().strip("'").replace("$", "")
        if sheet_name and cell_range:
            ranges.append((sheet_name, cell_range))
    if not ranges:
        raise SpreadsheetBenchV2LayoutError("answer_position does not contain a usable cell range")
    return ranges


def _range_cells(cell_range: str, expected_sheet: Any, actual_sheet: Any) -> Iterable[tuple[int, int]]:
    column_only = re.fullmatch(r"(?P<left>[A-Z]{1,3}):(?P<right>[A-Z]{1,3})", cell_range, flags=re.IGNORECASE)
    if column_only:
        min_column = column_index_from_string(column_only.group("left"))
        max_column = column_index_from_string(column_only.group("right"))
        min_row = 1
        max_row = max(expected_sheet.max_row, actual_sheet.max_row)
    else:
        min_column, min_row, max_column, max_row = range_boundaries(cell_range)
    for row in range(min_row, max_row + 1):
        for column in range(min_column, max_column + 1):
            yield row, column


def _value_or_formula_equal(expected: Any, actual: Any) -> bool:
    if isinstance(expected, float) and isinstance(actual, float) and math.isnan(expected) and math.isnan(actual):
        return True
    return expected == actual


def _style_signature(cell: Any) -> tuple[Any, ...]:
    return (
        cell.number_format,
        str(cell.font),
        str(cell.fill),
        str(cell.border),
        str(cell.alignment),
        str(cell.protection),
    )


class SpreadsheetBenchV2OfflineScorer:
    """Post-finalization logical scorer for SpreadsheetBench v2 public task roots.

    Gold workbooks and answer locators remain in the source dataset and are resolved
    only inside this scorer. They are never returned to the caller or copied into a
    runtime task directory.
    """

    def __init__(self, *, source_root: str | Path, enabled: bool = True) -> None:
        self.source_root = Path(source_root).expanduser().resolve()
        self.enabled = enabled
        self._manifest = None
        self._tasks_by_public_id: dict[str, Any] | None = None

    def _task(self, task_id: str):
        if self._manifest is None:
            self._manifest = build_spreadsheetbench_v2_manifest(self.source_root)
        if not re.fullmatch(r"task-[0-9a-f]{32}", str(task_id)):
            raise SpreadsheetBenchV2LayoutError(f"Invalid SpreadsheetBench v2 public task id: {task_id!r}")
        if self._tasks_by_public_id is None:
            indexed: dict[str, Any] = {}
            for task in self._manifest.tasks:
                opaque_id = public_task_id(task.suite, task.source_id)
                if opaque_id in indexed:
                    raise SpreadsheetBenchV2LayoutError(f"Duplicate SpreadsheetBench v2 public task id: {opaque_id}")
                indexed[opaque_id] = task
            self._tasks_by_public_id = indexed
        try:
            return self._tasks_by_public_id[str(task_id)]
        except KeyError as exc:
            raise SpreadsheetBenchV2LayoutError(
                f"Unknown SpreadsheetBench v2 public task id: {task_id!r}"
            ) from exc

    def score(self, task_id: str, output_files: list[str], *, finalized: bool) -> dict[str, Any]:
        if not finalized:
            raise ValueError("SpreadsheetBenchV2OfflineScorer may only run after finalization")
        started = time.time()
        report: dict[str, Any] = {
            "source": "spreadsheetbench_v2_offline_logical_scorer",
            "provider_mode": "oracle",
            "visible_to_runtime": False,
            "used_for_repair": False,
            "scored": True,
            "score": 0.0,
            "success": False,
            "metric_scope": (
                "answer_position cells only: exact cell values/formulas and display styles "
                "(number format, font, fill, border, alignment, protection)"
            ),
            "error": None,
        }
        try:
            if not self.enabled:
                report.update({"scored": False, "score": None, "evaluation_status": "unscored_disabled", "error": "disabled"})
                return report
            task = self._task(task_id)
            if task.suite == "Visualization":
                report.update(
                    {
                        "scored": False,
                        "score": None,
                        "evaluation_status": "unscored_no_trusted_evaluator",
                        "metric_scope": "none",
                        "error": UNSCORED_VISUALIZATION_REASON,
                    }
                )
                return report
            if task.suite not in SCORABLE_SUITES:
                raise SpreadsheetBenchV2LayoutError(f"Unsupported SpreadsheetBench v2 suite: {task.suite}")

            candidates = _workbook_candidates(output_files)
            if not candidates:
                report.update({"error": "missing output workbook", "evaluation_status": "scored"})
                return report
            if len(candidates) != 1:
                report.update(
                    {
                        "scored": False,
                        "score": None,
                        "evaluation_status": "unscored_output_ambiguity",
                        "failure_class": "output_ambiguity",
                        "error": f"ambiguous output workbook selection: {len(candidates)} candidates",
                        "output_candidates": [str(path) for path in candidates],
                    }
                )
                return report

            expected = openpyxl.load_workbook(task.offline_evaluation.gold_workbook_path, data_only=False)
            actual = openpyxl.load_workbook(candidates[0], data_only=False)
            try:
                answer_locator = task.offline_evaluation.answer_locator
                if not answer_locator:
                    raise SpreadsheetBenchV2LayoutError(f"Missing answer_position for {task.task_key}")
                value_or_formula_mismatches = 0
                style_mismatches = 0
                structure_mismatches = 0
                examples: list[dict[str, str]] = []
                for sheet_name, cell_range in _answer_ranges(answer_locator, expected.sheetnames):
                    if sheet_name not in actual.sheetnames:
                        structure_mismatches += 1
                        if len(examples) < 20:
                            examples.append({"kind": "missing_sheet", "sheet": sheet_name})
                        continue
                    expected_sheet = expected[sheet_name]
                    actual_sheet = actual[sheet_name]
                    for row, column in _range_cells(cell_range, expected_sheet, actual_sheet):
                        expected_cell = expected_sheet.cell(row=row, column=column)
                        actual_cell = actual_sheet.cell(row=row, column=column)
                        if not _value_or_formula_equal(expected_cell.value, actual_cell.value):
                            value_or_formula_mismatches += 1
                            if len(examples) < 20:
                                examples.append(
                                    {"kind": "value_or_formula", "sheet": sheet_name, "cell": expected_cell.coordinate}
                                )
                        if _style_signature(expected_cell) != _style_signature(actual_cell):
                            style_mismatches += 1
                            if len(examples) < 20:
                                examples.append({"kind": "style", "sheet": sheet_name, "cell": expected_cell.coordinate})
                success = value_or_formula_mismatches == 0 and style_mismatches == 0 and structure_mismatches == 0
                report.update(
                    {
                        "score": 1.0 if success else 0.0,
                        "success": success,
                        "evaluation_status": "scored",
                        "value_or_formula_mismatch_count": value_or_formula_mismatches,
                        "style_mismatch_count": style_mismatches,
                        "structure_mismatch_count": structure_mismatches,
                        "mismatch_examples": examples,
                    }
                )
            finally:
                expected.close()
                actual.close()
        except Exception as exc:
            report.update(
                {
                    "scored": False,
                    "score": None,
                    "evaluation_status": "infrastructure_or_scorer_error",
                    "failure_class": "infrastructure-or-scorer-error",
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
        finally:
            report["elapsed_sec"] = time.time() - started
        return report
