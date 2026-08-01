from __future__ import annotations

from pathlib import Path

from processing_sdk_cc.internal.runtime.standalone_runner import _pre_execution_script_guard


def test_pre_execution_guard_blocks_saving_data_only_workbook(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    script.write_text(
        "from openpyxl import load_workbook\n"
        "wb = load_workbook('input.xlsx', data_only=True)\n"
        "wb.create_sheet('Summary')\n"
        "wb.save('output.xlsx')\n",
        encoding="utf-8",
    )

    guard = _pre_execution_script_guard(script)

    assert guard["valid"] is False
    assert guard["issues"][0]["code"] == "data_only_workbook_saved"
    assert guard["issues"][0]["repair_scope"] == "workbook_formula_preservation"


def test_pre_execution_guard_allows_separate_data_only_reader(tmp_path: Path) -> None:
    script = tmp_path / "solution.py"
    script.write_text(
        "import openpyxl\n"
        "cached = openpyxl.load_workbook('input.xlsx', data_only=True)\n"
        "editable = openpyxl.load_workbook('input.xlsx', data_only=False)\n"
        "editable['Summary']['A1'] = cached.active['A1'].value\n"
        "editable.save('output.xlsx')\n",
        encoding="utf-8",
    )

    guard = _pre_execution_script_guard(script)

    assert guard["valid"] is True
