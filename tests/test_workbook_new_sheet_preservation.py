from __future__ import annotations

import shutil
from pathlib import Path

from openpyxl import Workbook, load_workbook

from processing_sdk_cc.internal.runtime.workbook_evidence import review_workbook_output_evidence


def _input_workbook(path: Path) -> None:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Business Unit"
    sheet["A1"] = "Amount"
    sheet["A2"] = 10
    sheet["A3"] = "=SUM(A2:A2)"
    workbook.save(path)


def _review(raw: Path, output: Path) -> dict:
    return review_workbook_output_evidence(
        task_objective="Consolidate the business-unit worksheets into a new Summary worksheet.",
        raw_paths=[raw],
        processed_files=[str(output)],
        workbook_task_contract={},
    )


def test_new_sheet_task_preserves_existing_workbook_content(tmp_path: Path) -> None:
    raw = tmp_path / "input.xlsx"
    output = tmp_path / "output.xlsx"
    _input_workbook(raw)
    shutil.copy2(raw, output)
    workbook = load_workbook(output, data_only=False)
    workbook.create_sheet("Summary")["A1"] = 10
    workbook.save(output)

    report = _review(raw, output)

    assert report["valid"] is True
    check = report["public_semantic_checks"][0]
    assert check["new_sheets"] == ["Summary"]
    assert check["changed_existing_cell_count"] == 0


def test_new_sheet_task_blocks_formula_loss_in_existing_sheets(tmp_path: Path) -> None:
    raw = tmp_path / "input.xlsx"
    output = tmp_path / "output.xlsx"
    _input_workbook(raw)
    workbook = load_workbook(raw, data_only=True)
    workbook.create_sheet("Summary")["A1"] = 10
    workbook.save(output)

    report = _review(raw, output)

    assert report["valid"] is False
    check = report["public_semantic_checks"][0]
    assert check["changed_existing_cells"] == ["Business Unit!A3"]
    assert check["blocking_issues"][0]["code"] == "workbook_existing_content_changed_during_new_sheet_task"


def test_new_sheet_task_requires_a_new_sheet(tmp_path: Path) -> None:
    raw = tmp_path / "input.xlsx"
    output = tmp_path / "output.xlsx"
    _input_workbook(raw)
    shutil.copy2(raw, output)

    report = _review(raw, output)

    assert report["valid"] is False
    check = report["public_semantic_checks"][0]
    assert check["blocking_issues"][0]["code"] == "workbook_requested_new_sheet_missing"
