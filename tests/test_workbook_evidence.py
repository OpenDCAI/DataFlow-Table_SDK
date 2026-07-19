from __future__ import annotations

from datetime import datetime

from openpyxl import Workbook

from processing_sdk_cc.internal.bench.build_worker_task_workbench import _public_semantic_focus
from processing_sdk_cc.internal.runtime.workbook_evidence import review_workbook_output_evidence


def _write_book(path, value):
    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws["A1"] = value
    wb.save(path)


def test_workbook_evidence_blocks_unchanged_target_range(tmp_path):
    raw = tmp_path / "input.xlsx"
    out = tmp_path / "output.xlsx"
    _write_book(raw, "old")
    _write_book(out, "old")

    report = review_workbook_output_evidence(
        task_objective="Target range: Sheet1!A1",
        raw_paths=[raw],
        processed_files=[str(out)],
        workbook_task_contract={},
    )

    assert report["applies"] is True
    assert report["valid"] is False
    assert report["blocking_issues"][0]["code"] == "workbook_target_range_unchanged"


def test_workbook_evidence_accepts_changed_target_range(tmp_path):
    raw = tmp_path / "input.xlsx"
    out = tmp_path / "output.xlsx"
    _write_book(raw, "old")
    _write_book(out, "new")

    report = review_workbook_output_evidence(
        task_objective="Target range: Sheet1!A1",
        raw_paths=[raw],
        processed_files=[str(out)],
        workbook_task_contract={},
    )

    assert report["applies"] is True
    assert report["valid"] is True
    assert report["changed_target_cell_count"] == 1
    assert report["changed_target_cells"] == ["Sheet1!A1"]


def test_workbook_evidence_blocks_overwriting_completed_rows_during_continuation(tmp_path):
    raw = tmp_path / "input.xlsx"
    out = tmp_path / "output.xlsx"
    for path, existing_value in ((raw, 10), (out, 99)):
        wb = Workbook()
        ws = wb.active
        ws.title = "Sheet1"
        ws.append(["Key", "Result"])
        ws.append(["A", existing_value])
        ws.append(["B", None if path == raw else 20])
        wb.save(path)

    report = review_workbook_output_evidence(
        task_objective=(
            "I completed the first sample row for reference. Continue the table by filling missing results. "
            "Target range: Sheet1!A1:B3."
        ),
        raw_paths=[raw],
        processed_files=[str(out)],
        workbook_task_contract={},
    )

    checks = [
        check
        for check in report["public_semantic_checks"]
        if check["schema_version"] == "dataflow.sdk_workbook_continuation_target_preservation_evidence.v1"
    ]
    assert report["valid"] is False
    assert checks[0]["blocking_issues"][0]["code"] == "workbook_existing_target_value_overwritten_in_continuation"
    assert checks[0]["blocking_issues"][0]["cell"] == "Sheet1!B2"


def test_workbook_evidence_allows_explicit_existing_target_overwrite(tmp_path):
    raw = tmp_path / "input.xlsx"
    out = tmp_path / "output.xlsx"
    _write_book(raw, "old")
    _write_book(out, "new")

    report = review_workbook_output_evidence(
        task_objective="Recalculate and overwrite all existing target values. Target range: Sheet1!A1.",
        raw_paths=[raw],
        processed_files=[str(out)],
        workbook_task_contract={},
    )

    continuation_checks = [
        check
        for check in report["public_semantic_checks"]
        if check["schema_version"] == "dataflow.sdk_workbook_continuation_target_preservation_evidence.v1"
    ]
    assert continuation_checks == []
    assert report["valid"] is True


def test_workbook_evidence_binds_unsheeted_written_cell_on_single_sheet(tmp_path):
    raw = tmp_path / "input.xlsx"
    out = tmp_path / "output.xlsx"
    _write_book(raw, "old")
    _write_book(out, "old")
    from openpyxl import load_workbook

    wb = load_workbook(out)
    wb["Sheet1"]["K6"] = "=SUM(A1:A2)"
    wb.save(out)

    report = review_workbook_output_evidence(
        task_objective="The corrected formula should be placed into cell K6.",
        raw_paths=[raw],
        processed_files=[str(out)],
        workbook_task_contract={},
    )

    assert report["applies"] is True
    assert report["valid"] is True
    assert report["target_ranges"] == ["Sheet1!K6"]
    assert report["changed_target_cells"] == ["Sheet1!K6"]


def test_workbook_evidence_tolerates_stray_sheet_quote_in_target_range(tmp_path):
    raw = tmp_path / "input.xlsx"
    out = tmp_path / "output.xlsx"
    _write_book(raw, "old")
    _write_book(out, "new")

    report = review_workbook_output_evidence(
        task_objective="Target range: Sheet1'!A1.",
        raw_paths=[raw],
        processed_files=[str(out)],
        workbook_task_contract={},
    )

    assert report["applies"] is True
    assert report["valid"] is True
    assert report["target_ranges"] == ["Sheet1!A1"]


WORD_PAIR_TASK = (
    "Find all pairs of words where one word is identical to the other except that all instances of S "
    "in one word are replaced by the same vowel (A, E, I, O, or U) in the other word; words must be "
    "the same length and all non-S letters must match exactly. Output only those pairs (no headers) "
    "to columns G and H. Target sheet: Sheet1. Target range: Sheet1!G1:H2."
)


def _write_word_pair_book(path, pairs):
    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    for row, word in enumerate(["BASS", "BAAA", "CATS", "CATA"], start=1):
        ws.cell(row=row, column=1).value = word
    for row, pair in enumerate(pairs, start=1):
        ws.cell(row=row, column=7).value = pair[0]
        ws.cell(row=row, column=8).value = pair[1]
    wb.save(path)


def test_workbook_word_pair_evidence_accepts_public_candidate_set(tmp_path):
    raw = tmp_path / "input.xlsx"
    out = tmp_path / "output.xlsx"
    _write_word_pair_book(raw, [])
    _write_word_pair_book(out, [("BASS", "BAAA"), ("CATS", "CATA")])

    report = review_workbook_output_evidence(
        task_objective=WORD_PAIR_TASK,
        raw_paths=[raw],
        processed_files=[str(out)],
        workbook_task_contract={},
    )

    semantic = report["public_semantic_checks"][0]
    assert report["valid"] is True
    assert semantic["applies"] is True
    assert semantic["valid"] is True
    assert semantic["evidence"]["source_column"] == "A"
    assert semantic["evidence"]["expected_pair_count"] == 2


def test_workbook_word_pair_evidence_blocks_wrong_public_pair_set(tmp_path):
    raw = tmp_path / "input.xlsx"
    out = tmp_path / "output.xlsx"
    _write_word_pair_book(raw, [])
    _write_word_pair_book(out, [("KAGOULE", "KAGOULS"), ("CATS", "CATA")])

    report = review_workbook_output_evidence(
        task_objective=WORD_PAIR_TASK,
        raw_paths=[raw],
        processed_files=[str(out)],
        workbook_task_contract={},
    )

    semantic = report["public_semantic_checks"][0]
    assert report["valid"] is False
    assert semantic["valid"] is False
    codes = {issue["code"] for issue in semantic["blocking_issues"]}
    assert "word_pair_public_candidate_set_mismatch" in codes


def test_worker_public_semantic_focus_surfaces_blocking_checks():
    session = {
        "task_bundle": {
            "attempts": [
                {
                    "attempt_index": 1,
                    "workbook_evidence_report": {
                        "public_semantic_checks": [
                            {
                                "schema_version": "dataflow.sdk_workbook_word_pair_evidence.v1",
                                "applies": True,
                                "valid": False,
                                "blocking_issues": [{"code": "word_pair_public_candidate_set_mismatch"}],
                                "warnings": [],
                                "evidence": {"expected_pair_count": 2, "output_pair_count": 1},
                            }
                        ]
                    },
                }
            ]
        }
    }

    focus = _public_semantic_focus(session)

    assert focus["check_count"] == 1
    assert focus["blocking_check_count"] == 1
    assert focus["checks"][0]["blocking_issue_codes"] == ["word_pair_public_candidate_set_mismatch"]


def test_worker_public_semantic_focus_can_recompute_posthoc_from_public_artifacts(tmp_path):
    run_dir = tmp_path / "run" / "spreadsheetbench" / "146-49"
    workspace = run_dir / "workspace"
    output_dir = run_dir / "attempts" / "attempt_1" / "output"
    workspace.mkdir(parents=True)
    output_dir.mkdir(parents=True)
    raw = workspace / "input.xlsx"
    out = output_dir / "output.xlsx"
    _write_word_pair_book(raw, [])
    _write_word_pair_book(out, [("KAGOULE", "KAGOULS"), ("CATS", "CATA")])
    session = {
        "task_bundle": {
            "public_task": {"task_objective": WORD_PAIR_TASK},
            "run_dir": str(run_dir),
            "output_files": [str(out)],
            "attempts": [],
        }
    }

    focus = _public_semantic_focus(session)

    assert focus["check_count"] == 1
    assert focus["blocking_check_count"] == 1
    assert focus["checks"][0]["source"] == "posthoc_public_input_output"


def test_workbook_evidence_blocks_unsupported_target_formula(tmp_path):
    raw = tmp_path / "input.xlsx"
    out = tmp_path / "output.xlsx"
    _write_book(raw, "old")
    _write_book(out, "old")

    from openpyxl import load_workbook

    wb = load_workbook(out)
    wb["Sheet1"]["A1"] = "=_xludf.MAXIFS(B:B,C:C,\"US\")"
    wb.save(out)

    report = review_workbook_output_evidence(
        task_objective="Write the corrected formula. Target range: Sheet1!A1",
        raw_paths=[raw],
        processed_files=[str(out)],
        workbook_task_contract={},
    )

    checks = {
        check["schema_version"]: check
        for check in report["public_semantic_checks"]
    }
    formula_check = checks["dataflow.sdk_workbook_formula_error_evidence.v1"]
    assert report["valid"] is False
    assert formula_check["valid"] is False
    assert formula_check["blocking_issues"][0]["code"] == "workbook_target_formula_unsupported_xludf"


def test_workbook_evidence_blocks_date_text_in_date_formatted_target(tmp_path):
    raw = tmp_path / "input.xlsx"
    out = tmp_path / "output.xlsx"

    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws["B2"] = datetime(2021, 1, 4)
    ws["B2"].number_format = "d-mmm-yy"
    wb.save(raw)

    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws["B2"] = "2021-01-04 00:00:00"
    ws["B2"].number_format = "d-mmm-yy"
    wb.save(out)

    report = review_workbook_output_evidence(
        task_objective="Copy the Date column. Target range: Sheet1!B2",
        raw_paths=[raw],
        processed_files=[str(out)],
        workbook_task_contract={},
    )

    date_checks = [
        check
        for check in report["public_semantic_checks"]
        if check["schema_version"] == "dataflow.sdk_workbook_date_text_type_evidence.v1"
    ]
    assert report["valid"] is False
    assert date_checks[0]["blocking_issues"][0]["code"] == "workbook_date_like_text_in_date_target"


def test_workbook_evidence_blocks_whitespace_when_blank_requested(tmp_path):
    raw = tmp_path / "input.xlsx"
    out = tmp_path / "output.xlsx"
    _write_book(raw, 0)
    _write_book(out, " ")

    report = review_workbook_output_evidence(
        task_objective="Make zeros display as blanks. Target range: Sheet1!A1",
        raw_paths=[raw],
        processed_files=[str(out)],
        workbook_task_contract={},
    )

    blank_checks = [
        check
        for check in report["public_semantic_checks"]
        if check["schema_version"] == "dataflow.sdk_workbook_blank_text_evidence.v1"
    ]
    assert report["valid"] is False
    assert blank_checks[0]["blocking_issues"][0]["code"] == "workbook_blank_requested_but_whitespace_text"


def test_workbook_evidence_blocks_static_value_when_formula_expected(tmp_path):
    raw = tmp_path / "input.xlsx"
    out = tmp_path / "output.xlsx"

    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws["A1"] = "=SUM(B1:C1)"
    wb.save(raw)

    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws["A1"] = 12
    wb.save(out)

    report = review_workbook_output_evidence(
        task_objective="Fix the formula in the target cell. Target range: Sheet1!A1",
        raw_paths=[raw],
        processed_files=[str(out)],
        workbook_task_contract={},
    )

    formula_checks = [
        check
        for check in report["public_semantic_checks"]
        if check["schema_version"] == "dataflow.sdk_workbook_formula_static_target_evidence.v1"
    ]
    assert report["valid"] is False
    assert formula_checks[0]["blocking_issues"][0]["code"] == "workbook_formula_expected_but_static_target"


def test_workbook_evidence_treats_excel_retrieve_question_as_formula_route(tmp_path):
    raw = tmp_path / "input.xlsx"
    out = tmp_path / "output.xlsx"

    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws["G2"] = None
    wb.save(raw)

    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws["G2"] = "matched-id"
    wb.save(out)

    report = review_workbook_output_evidence(
        task_objective="How can I retrieve the matching ID in Excel? Target range: Sheet1!G2",
        raw_paths=[raw],
        processed_files=[str(out)],
        workbook_task_contract={},
    )

    formula_checks = [
        check
        for check in report["public_semantic_checks"]
        if check["schema_version"] == "dataflow.sdk_workbook_formula_static_target_evidence.v1"
    ]
    assert report["valid"] is False
    assert formula_checks[0]["blocking_issues"][0]["code"] == "workbook_formula_expected_but_static_target"


def test_workbook_evidence_blocks_header_label_case_mismatch(tmp_path):
    raw = tmp_path / "input.xlsx"
    out = tmp_path / "output.xlsx"

    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws["C1"] = "CHEP"
    ws["D1"] = "LOSCAM"
    ws["A2"] = None
    wb.save(raw)

    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws["A2"] = "Chep"
    wb.save(out)

    report = review_workbook_output_evidence(
        task_objective="Configure A2 based on which corresponding source column contains numeric values. Target range: Sheet1!A2",
        raw_paths=[raw],
        processed_files=[str(out)],
        workbook_task_contract={},
    )

    label_checks = [
        check
        for check in report["public_semantic_checks"]
        if check["schema_version"] == "dataflow.sdk_workbook_header_label_case_evidence.v1"
    ]
    assert report["valid"] is False
    assert label_checks[0]["blocking_issues"][0]["code"] == "workbook_header_label_case_mismatch"


def test_workbook_evidence_blocks_dropped_blank_formula_guard(tmp_path):
    raw = tmp_path / "input.xlsx"
    out = tmp_path / "output.xlsx"

    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws["A1"] = '=IF(B1="","",SUM(B1:C1))'
    wb.save(raw)

    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws["A1"] = "=SUM(B1:C1)"
    wb.save(out)

    report = review_workbook_output_evidence(
        task_objective="Modify the formula in the target cell. Target range: Sheet1!A1",
        raw_paths=[raw],
        processed_files=[str(out)],
        workbook_task_contract={},
    )

    guard_checks = [
        check
        for check in report["public_semantic_checks"]
        if check["schema_version"] == "dataflow.sdk_workbook_formula_guard_preservation_evidence.v1"
    ]
    assert report["valid"] is False
    assert guard_checks[0]["blocking_issues"][0]["code"] == "workbook_formula_blank_guard_dropped"


def test_workbook_evidence_blocks_formula_template_placeholder(tmp_path):
    raw = tmp_path / "input.xlsx"
    out = tmp_path / "output.xlsx"
    _write_book(raw, "old")
    _write_book(out, "old")

    from openpyxl import load_workbook

    wb = load_workbook(out)
    wb["Sheet1"]["A1"] = "=IF(SUM(B1:B2)=0,,{sumproduct_formula})"
    wb.save(out)

    report = review_workbook_output_evidence(
        task_objective="Write the formula in the target cell. Target range: Sheet1!A1",
        raw_paths=[raw],
        processed_files=[str(out)],
        workbook_task_contract={},
    )

    formula_checks = [
        check
        for check in report["public_semantic_checks"]
        if check["schema_version"] == "dataflow.sdk_workbook_formula_error_evidence.v1"
    ]
    codes = {issue["code"] for issue in formula_checks[0]["blocking_issues"]}
    assert report["valid"] is False
    assert "workbook_target_formula_unresolved_placeholder" in codes
    assert "workbook_target_formula_malformed_if_blank_branch" in codes


def test_workbook_evidence_blocks_arithmetic_criteria_range_in_sumifs(tmp_path):
    raw = tmp_path / "input.xlsx"
    out = tmp_path / "output.xlsx"
    _write_book(raw, "old")
    _write_book(out, "old")

    from openpyxl import load_workbook

    wb = load_workbook(out)
    wb["Sheet1"]["A1"] = '=SUMIFS(C:C,A:A+B:B,">=1")'
    wb.save(out)

    report = review_workbook_output_evidence(
        task_objective="Write formulas to sum values by a date and time window. Target range: Sheet1!A1",
        raw_paths=[raw],
        processed_files=[str(out)],
        workbook_task_contract={},
    )

    formula_checks = [
        check
        for check in report["public_semantic_checks"]
        if check["schema_version"] == "dataflow.sdk_workbook_formula_error_evidence.v1"
    ]
    assert report["valid"] is False
    assert formula_checks[0]["blocking_issues"][0]["code"] == "workbook_target_formula_invalid_criteria_range_expression"


def test_workbook_evidence_blocks_midnight_time_subtraction_without_wrap(tmp_path):
    raw = tmp_path / "input.xlsx"
    out = tmp_path / "output.xlsx"
    _write_book(raw, "old")
    _write_book(out, "old")

    from openpyxl import load_workbook

    wb = load_workbook(out)
    wb["Sheet1"]["A1"] = "=B1-TIME(0,30,0)"
    wb.save(out)

    report = review_workbook_output_evidence(
        task_objective="Create a cut off time half an hour before STD and handle midnight crossover. Target range: Sheet1!A1",
        raw_paths=[raw],
        processed_files=[str(out)],
        workbook_task_contract={},
    )

    formula_checks = [
        check
        for check in report["public_semantic_checks"]
        if check["schema_version"] == "dataflow.sdk_workbook_formula_error_evidence.v1"
    ]
    assert report["valid"] is False
    assert formula_checks[0]["blocking_issues"][0]["code"] == "workbook_time_subtraction_without_wrap"


def test_workbook_evidence_blocks_literal_dash_for_numeric_display(tmp_path):
    raw = tmp_path / "input.xlsx"
    out = tmp_path / "output.xlsx"

    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws["A1"] = 0
    ws["A1"].number_format = "0.00"
    wb.save(raw)

    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws["A1"] = "-"
    ws["A1"].number_format = "0.00"
    wb.save(out)

    report = review_workbook_output_evidence(
        task_objective="Display zero numeric balances as hyphens. Target range: Sheet1!A1",
        raw_paths=[raw],
        processed_files=[str(out)],
        workbook_task_contract={},
    )

    display_checks = [
        check
        for check in report["public_semantic_checks"]
        if check["schema_version"] == "dataflow.sdk_workbook_numeric_display_literal_evidence.v1"
    ]
    assert report["valid"] is False
    assert display_checks[0]["blocking_issues"][0]["code"] == "workbook_numeric_display_literal_text"


def test_workbook_evidence_allows_formula_or_shortcut_static_output(tmp_path):
    raw = tmp_path / "input.xlsx"
    out = tmp_path / "output.xlsx"

    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws["B1"] = None
    wb.save(raw)

    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws["B1"] = "911313316543722"
    wb.save(out)

    report = review_workbook_output_evidence(
        task_objective="Create a formula or shortcut to convert the entire column in one step. Apply the results to column B. Target range: B1:B1.",
        raw_paths=[raw],
        processed_files=[str(out)],
        workbook_task_contract={},
    )

    formula_checks = [
        check
        for check in report["public_semantic_checks"]
        if check["schema_version"] == "dataflow.sdk_workbook_formula_static_target_evidence.v1"
    ]
    assert report["valid"] is True
    assert formula_checks == []


def test_workbook_evidence_allows_public_na_error_values(tmp_path):
    raw = tmp_path / "input.xlsx"
    out = tmp_path / "output.xlsx"

    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws["C2"] = "old"
    wb.save(raw)

    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws["C2"] = "#N/A"
    wb.save(out)

    report = review_workbook_output_evidence(
        task_objective="Delete all rows where column C is not the #N/A error value. Target range: 'Sheet1'!C2.",
        raw_paths=[raw],
        processed_files=[str(out)],
        workbook_task_contract={},
    )

    formula_checks = [
        check
        for check in report["public_semantic_checks"]
        if check["schema_version"] == "dataflow.sdk_workbook_formula_error_evidence.v1"
    ]
    assert report["valid"] is True
    assert formula_checks == []


def test_workbook_evidence_parses_misquoted_public_ranges():
    from processing_sdk_cc.internal.runtime.workbook_evidence import _parse_sheet_range, _target_ranges

    assert _parse_sheet_range("Sheet1!'A2:N73") == ("Sheet1", "A2:N73")
    assert _parse_sheet_range("'Sheet2!'A1:C18'") == ("Sheet2", "A1:C18")
    assert _target_ranges("Target sheet: LISTS. Target range: A3:D32.", {}) == [("LISTS", "A3:D32")]


def test_workbook_evidence_allows_created_target_sheet(tmp_path):
    raw = tmp_path / "input.xlsx"
    out = tmp_path / "output.xlsx"

    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws["A1"] = "source"
    wb.save(raw)

    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws["A1"] = "source"
    target = wb.create_sheet("Sheet2")
    target["A1"] = "header"
    target["A2"] = "value"
    wb.save(out)

    report = review_workbook_output_evidence(
        task_objective="Put the results in Sheet2. Target sheet: Sheet2. Target range: A1:A2.",
        raw_paths=[raw],
        processed_files=[str(out)],
        workbook_task_contract={},
    )

    assert report["valid"] is True
    assert report["changed_target_cell_count"] == 2
