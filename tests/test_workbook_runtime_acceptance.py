from __future__ import annotations

import shutil
from pathlib import Path

from openpyxl import Workbook, load_workbook
from openpyxl.styles import PatternFill
from openpyxl.worksheet.table import Table
from openpyxl.workbook.defined_name import DefinedName

from processing_sdk_cc.internal.runtime.public_candidate_selector import (
    CandidateOrigin,
    PublicTaskEvidence,
    evaluate_public_candidate,
)
from processing_sdk_cc.internal.runtime.standalone_runner import (
    AttemptResult,
    _attempt_public_candidate,
    _workbook_evidence_valid,
)
from processing_sdk_cc.internal.runtime.tabular_ir import build_tabular_ir
from processing_sdk_cc.internal.runtime.workbook_evidence import review_workbook_output_evidence


def _base_workbook(path: Path) -> None:
    workbook = Workbook()
    data = workbook.active
    data.title = "Data"
    data.append(["Name", "Amount", "Result", "Outside"])
    data.append(["A", 10, "=B2*2", 1])
    data.append(["B", 20, "=B3*2", 2])
    data.append(["C", 30, "=B4*2", 3])
    keep = workbook.create_sheet("Keep")
    keep["A1"] = "preserve"
    workbook.save(path)


def _review(
    raw: Path,
    output: Path,
    *,
    objective: str = "Update target range Data!B2:C2 with the requested values and style.",
    contract: dict | None = None,
    tabular_ir: dict | None = None,
) -> dict:
    if contract is None:
        contract = {
            "task_contract": {
                "excel_range_constraints": {"public_target_ranges": ["Data!B2:C2"]}
            }
        }
    return review_workbook_output_evidence(
        task_objective=objective,
        raw_paths=[raw],
        processed_files=[str(output)],
        workbook_task_contract=contract,
        tabular_ir=tabular_ir,
    )


def _codes(report: dict) -> set[str]:
    return {
        str(item.get("code") or "")
        for item in report.get("blocking_issues") or []
        if isinstance(item, dict)
    }


def test_top_level_workbook_blocker_rejects_runtime_and_candidate_selection(tmp_path: Path) -> None:
    output = tmp_path / "candidate" / "output.xlsx"
    output.parent.mkdir()
    _base_workbook(output)
    report = {
        "applies": True,
        "valid": False,
        "blocking_issues": [{"code": "workbook_public_write_set_unresolved"}],
        "public_semantic_checks": [],
    }

    assert _workbook_evidence_valid(report) is False
    attempt = AttemptResult(
        attempt_index=1,
        payload_summary="",
        script_path="",
        hygiene_report={},
        execution_result={"returncode": 0, "output_files": [str(output)]},
        semantic_risk_report={"valid": True},
        workbook_evidence_report=report,
        plan_conformance_report={"valid": True},
        candidate_output_dir=str(output.parent),
    )
    task = PublicTaskEvidence(modality="workbook", preserve_workbook_outside_target=True)
    candidate = _attempt_public_candidate(
        candidate_id="candidate",
        origin=CandidateOrigin.MONOLITHIC,
        attempt=attempt,
        task_evidence=task,
    )
    evaluation = evaluate_public_candidate(candidate, task)

    assert candidate.public_checks_valid is False
    assert "public_check_blocked" in evaluation.hard_rejections
    assert any("workbook_public_write_set_unresolved" in item for item in evaluation.hard_rejections)
    assert evaluation.selectable is False


def test_existing_workbook_edit_without_public_write_set_fails_closed(tmp_path: Path) -> None:
    raw = tmp_path / "raw.xlsx"
    output = tmp_path / "output.xlsx"
    _base_workbook(raw)
    shutil.copy2(raw, output)
    workbook = load_workbook(output, data_only=False)
    workbook["Data"]["B2"] = 99
    workbook.save(output)

    report = _review(
        raw,
        output,
        objective="Update the workbook using the supplied information.",
        contract={},
    )

    assert report["valid"] is False
    assert "workbook_public_write_set_unresolved" in _codes(report)


def test_local_write_set_blocks_all_material_outside_changes(tmp_path: Path) -> None:
    raw = tmp_path / "raw.xlsx"
    output = tmp_path / "output.xlsx"
    _base_workbook(raw)
    shutil.copy2(raw, output)
    workbook = load_workbook(output, data_only=False)
    data = workbook["Data"]
    data["A2"] = "=1+1"
    data["A2"].fill = PatternFill(fill_type="solid", fgColor="FFFF00")
    data.merge_cells("C3:D3")
    data.row_dimensions[4].height = 33
    data.column_dimensions["D"].width = 25
    data.add_table(Table(displayName="OutsideTable", ref="D1:D4"))
    workbook.defined_names.add(DefinedName("OutsideName", attr_text="'Data'!$D$2:$D$4"))
    workbook.create_sheet("Extra")
    workbook._sheets.insert(0, workbook._sheets.pop())
    workbook.save(output)

    report = _review(raw, output)
    codes = _codes(report)
    mutation = report["public_semantic_checks"][0]

    assert report["valid"] is False
    assert "workbook_cells_changed_outside_public_write_set" in codes
    assert "workbook_sheet_set_changed_outside_write_set" in codes
    assert "workbook_sheet_order_changed_outside_write_set" in codes
    assert "workbook_merged_ranges_changed_outside_public_write_set" in codes
    assert "workbook_row_dimensions_changed_outside_public_write_set" in codes
    assert "workbook_column_dimensions_changed_outside_public_write_set" in codes
    assert "workbook_defined_names_changed_outside_public_write_set" in codes
    assert "workbook_tables_changed_outside_public_write_set" in codes
    assert mutation["evidence"]["cell_change_facets"]["cell_formulas"] == 1
    assert mutation["evidence"]["cell_change_facets"]["cell_styles"] == 1


def test_local_write_set_allows_value_formula_and_style_changes_inside_target(tmp_path: Path) -> None:
    raw = tmp_path / "raw.xlsx"
    output = tmp_path / "output.xlsx"
    _base_workbook(raw)
    shutil.copy2(raw, output)
    workbook = load_workbook(output, data_only=False)
    data = workbook["Data"]
    data["B2"] = 11
    data["C2"] = "=B2*3"
    data["C2"].fill = PatternFill(fill_type="solid", fgColor="00FF00")
    workbook.save(output)

    report = _review(raw, output)

    assert report["valid"] is True
    assert report["blocking_issues"] == []
    assert report["public_semantic_checks"][0]["evidence"]["inside_write_set_cell_change_count"] == 2


def test_public_global_structure_contract_expands_mutation_scope(tmp_path: Path) -> None:
    raw = tmp_path / "raw.xlsx"
    output = tmp_path / "output.xlsx"
    _base_workbook(raw)
    shutil.copy2(raw, output)
    workbook = load_workbook(output, data_only=False)
    workbook._sheets.reverse()
    data = workbook["Data"]
    data["A2"] = "changed"
    data.merge_cells("C3:D3")
    data.row_dimensions[4].height = 33
    data.column_dimensions["D"].width = 25
    data.add_table(Table(displayName="GlobalTable", ref="D1:D4"))
    workbook.defined_names.add(DefinedName("GlobalName", attr_text="'Data'!$D$2:$D$4"))
    workbook.save(output)
    contract = {
        "task_contract": {
            "workbook_mutation_scope": {
                "mode": "global_workbook",
                "allowed_facets": ["cells", "structure"],
            }
        }
    }

    report = _review(
        raw,
        output,
        objective="Apply the declared workbook-wide data and structural update.",
        contract=contract,
    )

    assert report["valid"] is True
    assert report["blocking_issues"] == []
    assert report["public_semantic_checks"][0]["scope"]["mode"] == "global_workbook"


def test_explicit_global_ir_scope_allows_workbook_wide_formatting(tmp_path: Path) -> None:
    raw = tmp_path / "raw.xlsx"
    output = tmp_path / "output.xlsx"
    _base_workbook(raw)
    shutil.copy2(raw, output)
    workbook = load_workbook(output, data_only=False)
    for worksheet in workbook.worksheets:
        for row in worksheet.iter_rows():
            for cell in row:
                cell.fill = PatternFill(fill_type="solid", fgColor="D9EAD3")
    workbook.save(output)
    objective = "Format the entire workbook with the requested cell style."
    tabular_ir = build_tabular_ir(
        task_objective=objective,
        workspace_manifest=[{"local_name": "raw.xlsx", "suffix": ".xlsx"}],
        data_profiling={},
        workbook_task_contract={},
    )

    report = _review(raw, output, objective=objective, contract={}, tabular_ir=tabular_ir)

    assert report["valid"] is True
    assert report["public_semantic_checks"][0]["scope"]["source"] == "explicit_public_global_workbook_wording"


def test_new_sheet_task_passes_when_all_existing_content_and_structure_are_preserved(tmp_path: Path) -> None:
    raw = tmp_path / "raw.xlsx"
    output = tmp_path / "output.xlsx"
    _base_workbook(raw)
    shutil.copy2(raw, output)
    workbook = load_workbook(output, data_only=False)
    summary = workbook.create_sheet("Summary")
    summary["A1"] = "Total"
    summary["A2"] = "=SUM(Data!B2:B4)"
    workbook.save(output)

    report = _review(
        raw,
        output,
        objective="Create a new Summary worksheet and consolidate the existing sheets into it.",
        contract={},
    )

    assert report["valid"] is True
    mutation = report["public_semantic_checks"][0]
    assert mutation["new_sheets"] == ["Summary"]
    assert mutation["changed_existing_cell_count"] == 0
