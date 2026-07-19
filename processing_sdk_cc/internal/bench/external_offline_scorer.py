"""Post-finalization scoring for standardized external benchmark tasks."""

from __future__ import annotations

import math
import time
from pathlib import Path
from typing import Any

import openpyxl


def _pick_workbook(output_files: list[str]) -> Path | None:
    for value in output_files:
        path = Path(value)
        if path.is_file() and path.suffix.casefold() in {".xlsx", ".xlsm"}:
            return path
    return None


def _values_equal(left: Any, right: Any) -> bool:
    if left in {None, ""} and right in {None, ""}:
        return True
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        if math.isnan(float(left)) and math.isnan(float(right)):
            return True
        return math.isclose(float(left), float(right), rel_tol=1e-9, abs_tol=1e-9)
    return left == right


def _style_signature(cell: Any) -> tuple[str, ...]:
    return (
        str(cell.font),
        str(cell.fill),
        str(cell.border),
        str(cell.alignment),
        str(cell.number_format),
        str(cell.protection),
    )


def score_finch_workbook(task_dir: Path, output_files: list[str]) -> dict[str, Any]:
    started = time.time()
    output = _pick_workbook(output_files)
    golden = task_dir / "gt.xlsx"
    report: dict[str, Any] = {
        "source": "finch_logical_workbook_exact_scorer",
        "provider_mode": "oracle",
        "visible_to_runtime": False,
        "used_for_repair": False,
        "scored": True,
        "metric_scope": "workbook sheets, cell values/formulas, cell styles, and merged ranges",
        "score": 0.0,
        "success": False,
        "error": None,
    }
    if output is None:
        report["error"] = "missing output workbook"
        report["elapsed_sec"] = time.time() - started
        return report
    if not golden.is_file():
        report.update({"scored": False, "metric_scope": "none", "error": "missing Finch gt.xlsx"})
        report["elapsed_sec"] = time.time() - started
        return report
    value_mismatches = 0
    style_mismatches = 0
    structure_mismatches = 0
    examples: list[dict[str, Any]] = []
    try:
        expected = openpyxl.load_workbook(golden, data_only=False)
        actual = openpyxl.load_workbook(output, data_only=False)
        if expected.sheetnames != actual.sheetnames:
            structure_mismatches += 1
            examples.append({"kind": "sheet_names", "expected": expected.sheetnames, "actual": actual.sheetnames})
        for sheet_name in expected.sheetnames:
            if sheet_name not in actual.sheetnames:
                continue
            expected_sheet = expected[sheet_name]
            actual_sheet = actual[sheet_name]
            if set(expected_sheet.merged_cells.ranges) != set(actual_sheet.merged_cells.ranges):
                structure_mismatches += 1
                if len(examples) < 20:
                    examples.append({"kind": "merged_ranges", "sheet": sheet_name})
            max_row = max(expected_sheet.max_row, actual_sheet.max_row)
            max_column = max(expected_sheet.max_column, actual_sheet.max_column)
            for row in range(1, max_row + 1):
                for column in range(1, max_column + 1):
                    expected_cell = expected_sheet.cell(row=row, column=column)
                    actual_cell = actual_sheet.cell(row=row, column=column)
                    if not _values_equal(expected_cell.value, actual_cell.value):
                        value_mismatches += 1
                        if len(examples) < 20:
                            examples.append(
                                {
                                    "kind": "value",
                                    "sheet": sheet_name,
                                    "cell": expected_cell.coordinate,
                                    "expected": expected_cell.value,
                                    "actual": actual_cell.value,
                                }
                            )
                    if _style_signature(expected_cell) != _style_signature(actual_cell):
                        style_mismatches += 1
                        if len(examples) < 20:
                            examples.append({"kind": "style", "sheet": sheet_name, "cell": expected_cell.coordinate})
        success = value_mismatches == 0 and style_mismatches == 0 and structure_mismatches == 0
        report.update(
            {
                "score": 1.0 if success else 0.0,
                "success": success,
                "value_mismatch_count": value_mismatches,
                "style_mismatch_count": style_mismatches,
                "structure_mismatch_count": structure_mismatches,
                "mismatch_examples": examples,
                "output_path": str(output),
                "golden_path": str(golden),
            }
        )
    except Exception as exc:
        report["error"] = repr(exc)
    report["elapsed_sec"] = time.time() - started
    return report


def score_external_task(dataset: str, task_dir: Path, output_files: list[str]) -> dict[str, Any]:
    if dataset == "sheetrm" and (task_dir / "eval.py").is_file():
        from tableflows.bench.offline_scorer import OfflineBenchmarkScorer

        report = OfflineBenchmarkScorer(task_dir / "eval.py", enabled=True).score(output_files, finalized=True)
        report.update(
            {
                "scored": True,
                "metric_scope": "SheetRM packaged evaluator; current standardized evaluators check workbook validity only",
            }
        )
        return report
    if dataset == "finch":
        return score_finch_workbook(task_dir, output_files)
    return {
        "source": "external_unscored",
        "provider_mode": "oracle",
        "visible_to_runtime": False,
        "used_for_repair": False,
        "scored": False,
        "metric_scope": "none",
        "score": 0.0,
        "success": False,
        "error": "standardized task has no offline oracle or evaluator",
    }
