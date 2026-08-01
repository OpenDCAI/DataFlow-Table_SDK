from __future__ import annotations

import inspect
import json
import zipfile
from pathlib import Path

import pytest
from openpyxl import Workbook, load_workbook
from openpyxl.comments import Comment
from openpyxl.styles import PatternFill

from processing_sdk_cc.internal.runtime.standalone_runner import _copy_inputs, _select_runtime_public_profile
from processing_sdk_cc.internal.runtime.tools import _load_sheet_role_overrides, safe_workbook_sheet_preview
from processing_sdk_cc.internal.runtime.public_profile import build_public_profile
from processing_sdk_cc.internal.runtime.workbook_sheet_roles import (
    classify_sheet_role,
    formula_shape,
    isolate_workbook_sheet_values,
    resolve_sheet_role,
)


ANSWER_SENTINEL = "A02_EXPECTED_SECRET_7C4E"
TEMPLATE_SENTINEL = "A02_TEMPLATE_SECRET_91BD"
COMMENT_SENTINEL = "A02_COMMENT_SECRET_E123"
FORMULA_SENTINEL = "A02_FORMULA_SECRET_F456"


def _build_workbook(path: Path) -> None:
    workbook = Workbook()
    source = workbook.active
    source.title = "Source Data"
    source["A1"] = "source-visible"
    source["A2"] = 17
    source["B2"] = "=A2*2"
    source["A2"].fill = PatternFill(fill_type="solid", fgColor="00FF00")
    source.column_dimensions["A"].width = 22

    expected = workbook.create_sheet("Ground-Truth 1")
    expected["A1"] = ANSWER_SENTINEL
    expected["A2"] = f'=IF(A1=42,"{FORMULA_SENTINEL}","other")'
    expected["A1"].comment = Comment(COMMENT_SENTINEL, "tester")
    expected["A1"].hyperlink = "https://example.invalid/private-answer"
    expected["A1"].fill = PatternFill(fill_type="solid", fgColor="FFFF00")
    expected.merge_cells("C1:D2")

    template = workbook.create_sheet("Example_Template")
    template["A1"] = TEMPLATE_SENTINEL
    template["B2"] = "=SUM('Source Data'!A2,99)"
    template["B2"].fill = PatternFill(fill_type="solid", fgColor="00FFFF")
    workbook.save(path)


def _archive_text(path: Path) -> str:
    chunks: list[str] = []
    with zipfile.ZipFile(path) as archive:
        for name in archive.namelist():
            if name.endswith((".xml", ".rels", ".txt")):
                chunks.append(archive.read(name).decode("utf-8", errors="ignore"))
    return "\n".join(chunks)


def test_role_classifier_handles_exact_and_normalized_names() -> None:
    for name in (
        "Expected",
        "Answer Sheet",
        "solution_2",
        "Gold",
        "GROUND-TRUTH 1",
        "Reference Answer (3)",
    ):
        assert classify_sheet_role(name).role == "answer_like"
        assert classify_sheet_role(name).values_accessible is False
    for name in ("Template", "Example_Template", "Sample Output", "Reference 2"):
        assert classify_sheet_role(name).role == "template_like"
        assert classify_sheet_role(name).values_accessible is False
    assert classify_sheet_role("Gold Prices").role == "source"
    assert classify_sheet_role("Numbering Reference").role == "source"
    assert classify_sheet_role("Source Data").values_accessible is True


def test_generic_reference_name_requires_explicit_public_source_role(tmp_path: Path) -> None:
    assert resolve_sheet_role("Reference", task_objective="").is_isolated
    resolved = resolve_sheet_role(
        "Reference",
        task_objective="Use the 'Reference' sheet as a lookup source for the requested calculation.",
    )
    assert resolved.role == "source"
    assert resolved.values_accessible is True
    assert resolved.basis == "public_task_explicitly_designates_generic_name_as_source"
    assert resolve_sheet_role(
        "Expected",
        task_objective="Use the 'Expected' sheet as a lookup source.",
    ).is_isolated

    workbook = Workbook()
    reference = workbook.active
    reference.title = "Reference"
    reference["A1"] = "legitimate-lookup-value"
    example = workbook.create_sheet("Example")
    example["A1"] = "example-value-must-stay-masked"
    expected = workbook.create_sheet("Expected")
    expected["A1"] = ANSWER_SENTINEL
    source_path = tmp_path / "generic_roles.xlsx"
    workbook.save(source_path)

    workspace = tmp_path / "run" / "workspace"
    report_path = tmp_path / "run" / "sheet_role_isolation_report.json"
    manifest = _copy_inputs(
        [source_path],
        workspace,
        task_objective="Use the 'Reference' sheet as a lookup source and write the result to 'Expected'!A1.",
        isolation_report_path=report_path,
    )
    staged_path = Path(manifest[0]["workspace_path"])
    staged = load_workbook(staged_path, data_only=False)
    assert staged["Reference"]["A1"].value == "legitimate-lookup-value"
    assert staged["Example"]["A1"].value is None
    assert staged["Expected"]["A1"].value is None

    overrides = _load_sheet_role_overrides(workspace)
    reference_role = overrides[(staged_path.name.casefold(), "reference")]
    assert reference_role.values_accessible is True
    preview = safe_workbook_sheet_preview(
        staged_path,
        "Reference",
        sheet_role=reference_role,
    )
    assert preview["preview"][0][0] == "legitimate-lookup-value"


def test_staged_workbook_masks_role_values_and_preserves_normal_source(tmp_path: Path) -> None:
    source_path = tmp_path / "public_input.xlsx"
    workspace = tmp_path / "workspace"
    report_path = tmp_path / "sheet_role_isolation_report.json"
    _build_workbook(source_path)

    manifest = _copy_inputs(
        [source_path],
        workspace,
        task_objective="Write the requested output to target sheet 'Ground-Truth 1'!A1:A2.",
        isolation_report_path=report_path,
    )
    staged_path = Path(manifest[0]["workspace_path"])
    staged = load_workbook(staged_path, data_only=False)

    assert staged["Source Data"]["A1"].value == "source-visible"
    assert staged["Source Data"]["A2"].value == 17
    assert staged["Source Data"]["B2"].value == "=A2*2"
    assert staged["Source Data"]["A2"].fill.fgColor.rgb == "0000FF00"
    assert staged["Source Data"].column_dimensions["A"].width == 22

    assert staged["Ground-Truth 1"]["A1"].value is None
    assert staged["Ground-Truth 1"]["A2"].value is None
    assert staged["Ground-Truth 1"]["A1"].comment is None
    assert staged["Ground-Truth 1"]["A1"].hyperlink is None
    assert staged["Ground-Truth 1"]["A1"].fill.fgColor.rgb == "00FFFF00"
    assert "C1:D2" in {str(item) for item in staged["Ground-Truth 1"].merged_cells.ranges}

    assert staged["Example_Template"]["A1"].value is None
    assert staged["Example_Template"]["B2"].value == "=NA()"
    assert staged["Example_Template"]["B2"].fill.fgColor.rgb == "0000FFFF"

    archive_text = _archive_text(staged_path)
    for sentinel in (ANSWER_SENTINEL, TEMPLATE_SENTINEL, COMMENT_SENTINEL, FORMULA_SENTINEL):
        assert sentinel not in archive_text

    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["evaluation_artifacts_used"] is False
    input_report = report["inputs"][0]
    isolated = {item["sheet"]: item for item in input_report["sheets"] if not item["values_accessible"]}
    assert isolated["Ground-Truth 1"]["action"] == "explicitly_mentioned_but_values_masked"
    assert isolated["Ground-Truth 1"]["masked_literal_cell_count"] == 1
    assert isolated["Ground-Truth 1"]["masked_formula_cell_count"] == 1
    assert isolated["Example_Template"]["role"] == "template_like"
    assert FORMULA_SENTINEL not in json.dumps(report, ensure_ascii=False)
    assert "Source Data" not in json.dumps(
        isolated["Example_Template"]["formula_shapes"], ensure_ascii=False
    )
    profile = build_public_profile(manifest, task_objective="Fill target sheet 'Ground-Truth 1'!A1:A2")
    role_policy = profile["inputs"][0]["sheet_role_policy"]
    assert role_policy["applied"] is True
    assert role_policy["isolated_sheet_count"] == 2
    assert ANSWER_SENTINEL not in json.dumps(profile, ensure_ascii=False)
    selected_profile = _select_runtime_public_profile(
        manifest,
        task_objective="Fill target sheet 'Ground-Truth 1'!A1:A2",
        provided_profile={"precomputed_preview": ANSWER_SENTINEL},
    )
    assert selected_profile["profile_policy"]["provided_profile_ignored_for_isolation"] is True
    assert ANSWER_SENTINEL not in json.dumps(selected_profile, ensure_ascii=False)


def test_tool_preview_masks_sensitive_roles_even_before_staging(tmp_path: Path) -> None:
    workbook_path = tmp_path / "input.xlsx"
    _build_workbook(workbook_path)

    expected = safe_workbook_sheet_preview(workbook_path, "Ground-Truth 1", rows=3, cols=3)
    template = safe_workbook_sheet_preview(workbook_path, "Example_Template", rows=3, cols=3)
    source = safe_workbook_sheet_preview(workbook_path, "Source Data", rows=3, cols=3)

    assert expected["values_accessible"] is False
    assert expected["preview"][0][0] == {"kind": "value_masked"}
    assert ANSWER_SENTINEL not in json.dumps(expected)
    assert FORMULA_SENTINEL not in json.dumps(expected)

    assert template["values_accessible"] is False
    assert template["preview"][0][0] == {"kind": "value_masked"}
    assert "formula" in template["preview"][1][1]["kind"]
    assert TEMPLATE_SENTINEL not in json.dumps(template)
    assert "Source Data" not in json.dumps(template)

    assert source["values_accessible"] is True
    assert source["preview"][0][0] == "source-visible"


def test_formula_shape_removes_references_and_literals() -> None:
    shape = formula_shape(f'=IF(\'Secret Sheet\'!A1=42,"{FORMULA_SENTINEL}",SUM(B1:B3))')
    assert "IF" in shape
    assert "SUM" in shape
    assert "Secret Sheet" not in shape
    assert "A1" not in shape
    assert "42" not in shape
    assert FORMULA_SENTINEL not in shape
    assert formula_shape("=PRIVATE_SECRET_UDF(A1)") == "FUNC:OTHER( REF )"


def test_runtime_prompts_and_lessons_do_not_encourage_value_transfer() -> None:
    root = Path(__file__).resolve().parents[1]
    runtime_text = "\n".join(
        path.read_text(encoding="utf-8", errors="ignore")
        for path in (
            root / "processing_sdk_cc/internal/runtime/experience_replay.py",
            root / "processing_sdk_cc/internal/runtime/prompts.py",
            root / "processing_sdk_cc/memory/lessons/core_table_lessons.yaml",
        )
    )
    lowered = runtime_text.casefold()
    assert "inspect public expected/example/template sheets" not in lowered
    assert "define the intended target range shape and values" not in lowered
    assert "inspect it as a public template" not in lowered
    assert "sheet role isolation" in lowered or "sheet-role" in lowered
    assert "never copy cell values or formulas from an isolated" in lowered


def test_policy_has_no_benchmark_or_task_specific_runtime_dependency() -> None:
    import processing_sdk_cc.internal.runtime.workbook_sheet_roles as policy

    source = inspect.getsource(policy)
    assert "processing_sdk_cc.internal.bench" not in source
    assert "task_id" not in source
    assert "score_rule" not in source
    assert "answer_position" not in source
    assert "offline_evaluation" not in source


def test_no_sensitive_sheet_value_copy_remains_in_runtime_finalizer() -> None:
    root = Path(__file__).resolve().parents[1] / "processing_sdk_cc/internal/finalizers/workbook/parts"
    text = "\n".join(path.read_text(encoding="utf-8", errors="ignore") for path in root.glob("*.py"))
    assert "_copy_public_expected_template" not in text
    assert "_copy_public_same_sheet_expected_template" not in text
    assert 'target_sheet_name = "Expected"' not in text
    assert "_apply_public_unpivot_lookup" not in text


def test_direct_isolation_skips_non_workbooks(tmp_path: Path) -> None:
    path = tmp_path / "source.csv"
    path.write_text("a\n1\n", encoding="utf-8")
    report = isolate_workbook_sheet_values(path, task_objective="")
    assert report["applied"] is False
    assert report["reason"] == "not_ooxml_workbook"


def test_macro_enabled_extension_remains_loadable_after_isolation(tmp_path: Path) -> None:
    path = tmp_path / "source.xlsm"
    workbook = Workbook()
    workbook.active.title = "Expected"
    workbook.active["A1"] = ANSWER_SENTINEL
    workbook.save(path)

    report = isolate_workbook_sheet_values(path, task_objective="")

    assert report["applied"] is True
    isolated = load_workbook(path, data_only=False, keep_vba=False)
    try:
        assert isolated["Expected"]["A1"].value is None
    finally:
        isolated.close()


def test_legacy_workbook_fails_closed_instead_of_staging_unmasked_bytes(tmp_path: Path) -> None:
    path = tmp_path / "legacy.xls"
    path.write_bytes(b"legacy-workbook-placeholder")
    with pytest.raises(RuntimeError, match="unsupported_legacy_workbook"):
        isolate_workbook_sheet_values(path, task_objective="")

    workspace = tmp_path / "workspace"
    with pytest.raises(RuntimeError, match="unsupported_legacy_workbook"):
        _copy_inputs([path], workspace, task_objective="")
    assert not list(workspace.iterdir())
