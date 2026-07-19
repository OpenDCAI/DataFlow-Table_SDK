from __future__ import annotations

import json
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import PatternFill
from openpyxl.worksheet.table import Table, TableStyleInfo
from openpyxl.workbook.defined_name import DefinedName

from processing_sdk_cc.internal.runtime.orchestrator import _compact_data_profile
from processing_sdk_cc.internal.runtime.prompts import WORKBOOK_EDITOR_SYSTEM
from processing_sdk_cc.internal.runtime.public_profile import build_public_profile
from processing_sdk_cc.internal.runtime.workbook_public_profile import profile_workbook


def _build_workbook(path: Path) -> None:
    workbook = Workbook()
    calc = workbook.active
    calc.title = "Calc"
    calc["A1"] = "Input"
    calc["B1"] = "Result"
    yellow = PatternFill(fill_type="solid", fgColor="FFF2CC")
    for row in range(2, 7):
        calc.cell(row=row, column=1, value=row)
        calc.cell(row=row, column=2).fill = yellow
    for row in (2, 3, 4, 6):
        calc.cell(row=row, column=2, value=f'=IF(A{row}="","",A{row}*2)')
    for row in range(2, 5):
        calc.cell(row=row, column=4).fill = yellow
    calc.merge_cells("F1:G1")
    calc["F1"] = "Merged"

    source = workbook.create_sheet("Source")
    source.append(["Key", "Value"])
    source.append(["a", 1])
    source.append(["b", 2])
    table = Table(displayName="PublicTable", ref="A1:B3")
    table.tableStyleInfo = TableStyleInfo(name="TableStyleMedium2", showRowStripes=True)
    source.add_table(table)

    workbook.defined_names.add(DefinedName("OutputArea", attr_text="'Calc'!$D$2:$D$4"))
    workbook.save(path)


def _sheet(profile: dict, name: str) -> dict:
    return next(item for item in profile["sheets"] if item["sheet"] == name)


def test_workbook_profile_exposes_bounded_target_and_formula_evidence(tmp_path: Path) -> None:
    path = tmp_path / "input.xlsx"
    _build_workbook(path)

    profile = profile_workbook(
        path,
        task_objective="Fill only Calc!D2:D4 and preserve the rest of the workbook.",
    )

    assert profile["schema_version"] == "dataflow.sdk_public_workbook_profile.v1"
    assert profile["profile_policy"] == {
        "source": "public_workbook_and_task_text_only",
        "candidate_regions_are_binding": False,
    }
    assert len(json.dumps(profile, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) <= 6000
    assert profile["profile_budget"]["serialized_utf8_bytes"] <= profile["profile_budget"]["max_tokens"]
    assert profile["profile_budget"]["serialized_utf8_bytes"] == len(
        json.dumps(profile, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )

    calc = _sheet(profile, "Calc")
    assert calc["content_used_range"] == "A1:F6"
    assert calc["formula_cell_count"] == 4
    assert calc["formula_density"] > 0
    assert calc["layout_summary"]["merged_ranges"] == ["F1:G1"]
    assert {item["name"] for item in calc["named_ranges"]} == {"OutputArea"}

    candidates = {item["range"]: item for item in calc["candidate_target_regions"]}
    assert candidates["D2:D4"]["evidence"] == ["task_text_range"]
    assert candidates["D2:D4"]["blank_cell_count"] == 3
    assert candidates["B5"]["confidence"] == "high"
    assert "formula_pattern_gap" in candidates["B5"]["evidence"]
    assert any("B5" in pattern["gap_cells"] for pattern in calc["adjacent_formula_patterns"])

    source = _sheet(profile, "Source")
    assert source["layout_summary"]["tables"] == [{"name": "PublicTable", "range": "A1:B3"}]


def test_build_public_profile_routes_workbooks_and_prompt_compaction_preserves_structure(tmp_path: Path) -> None:
    path = tmp_path / "input.xlsx"
    _build_workbook(path)
    data_profile = build_public_profile(
        [{"workspace_path": str(path), "input_index": 1}],
        task_objective="Complete the blank cells in Calc!B2:B6.",
    )

    workbook_input = data_profile["inputs"][0]
    assert workbook_input["input_name"] == "input1"
    assert workbook_input["schema_version"] == "dataflow.sdk_public_workbook_profile.v1"

    compact = _compact_data_profile(data_profile)
    prompt_profile = compact["inputs"][0]["workbook_profile"]
    assert prompt_profile["schema_version"] == "dataflow.sdk_public_workbook_profile.v1"
    assert _sheet(prompt_profile, "Calc")["candidate_target_regions"]
    assert prompt_profile["preservation_contract"]
    assert prompt_profile["profile_budget"]["max_tokens"] == 6000

    serialized = json.dumps(prompt_profile, ensure_ascii=False).casefold()
    for forbidden in ("task_id", "dataset", "expected", "evaluator"):
        assert forbidden not in serialized


def test_workbook_profile_reports_public_read_failure_without_raising(tmp_path: Path) -> None:
    path = tmp_path / "broken.xlsx"
    path.write_text("not a workbook", encoding="utf-8")

    profile = profile_workbook(path, task_objective="Edit the public workbook.")

    assert profile["schema_version"] == "dataflow.sdk_public_workbook_profile.v1"
    assert "read_error" in profile
    assert profile["profile_policy"] == {"source": "public_workbook_and_task_text_only"}


def test_workbook_profile_bounds_sparse_formula_gap_scans(tmp_path: Path) -> None:
    path = tmp_path / "sparse.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet["A2"] = 2
    sheet["B2"] = "=A2*2"
    sheet["A10000"] = 10000
    sheet["B10000"] = "=A10000*2"
    workbook.save(path)

    profile = profile_workbook(path)
    pattern = _sheet(profile, "Sheet")["adjacent_formula_patterns"][0]

    assert pattern["range"] == "B2:B10000"
    assert pattern["gap_scan_truncated"] is True
    assert pattern["gap_cells"] == []


def test_workbook_profile_trims_details_and_sheets_to_requested_budget(tmp_path: Path) -> None:
    path = tmp_path / "many_sheets.xlsx"
    workbook = Workbook()
    for index in range(16):
        sheet = workbook.active if index == 0 else workbook.create_sheet()
        sheet.title = f"Sheet{index + 1:02d}"
        for row in range(1, 8):
            sheet.cell(row=row, column=1, value=row)
            sheet.cell(row=row, column=2, value=f"=A{row}*2")
    workbook.save(path)

    profile = profile_workbook(path, task_objective="Fill only Sheet16!B3.", max_tokens=1800)
    actual_bytes = len(json.dumps(profile, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

    assert actual_bytes <= 1800
    assert profile["profile_budget"]["serialized_utf8_bytes"] == actual_bytes
    assert profile["profile_budget"]["truncated"] is True
    assert profile["omitted_sheet_count"] > 0
    assert profile["sheets"]
    assert any(sheet["sheet"] == "Sheet16" for sheet in profile["sheets"])


def test_workbook_specialist_prompt_is_generic_and_requires_bounded_mutation() -> None:
    assert "SpreadsheetBench" not in WORKBOOK_EDITOR_SYSTEM
    assert "exact write set" in WORKBOOK_EDITOR_SYSTEM
    assert "mutation budget" in WORKBOOK_EDITOR_SYSTEM
    assert "formula pattern" in WORKBOOK_EDITOR_SYSTEM
