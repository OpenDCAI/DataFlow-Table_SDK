from pathlib import Path

from processing_sdk_cc.internal.runtime.standalone_runner import _pre_execution_script_guard


def _guard(tmp_path: Path, script: str, **context: object) -> dict:
    path = tmp_path / "solution.py"
    path.write_text(script, encoding="utf-8")
    return _pre_execution_script_guard(path, **context)


FULL_REWRITE_SCRIPT = (
    "from openpyxl import load_workbook\n"
    "wb = load_workbook('input.xlsx')\n"
    "ws = wb['Summary']\n"
    "ws.delete_rows(1, ws.max_row)\n"
    "for values in rows:\n"
    "    ws.append(values)\n"
    "wb.save('output.xlsx')\n"
)


def test_blocks_full_existing_row_clear_followed_by_rewrite(tmp_path: Path) -> None:
    report = _guard(tmp_path, FULL_REWRITE_SCRIPT, task_objective="Update Summary!B2 only.")

    assert report["valid"] is False
    issue = next(item for item in report["issues"] if item["code"] == "existing_worksheet_full_clear_before_rewrite")
    assert issue["repair_scope"] == "workbook_bounded_mutation"
    assert "ws.delete_rows" in issue["detected_operations"]
    assert issue["detected_target_sheets"] == "Summary"
    assert issue["public_scope_mode"] == "unresolved"


def test_explicit_task_whole_sheet_replace_allows_bound_sheet(tmp_path: Path) -> None:
    report = _guard(
        tmp_path,
        FULL_REWRITE_SCRIPT,
        task_objective="Replace the entire 'Summary' worksheet with the supplied rows.",
    )

    assert report["valid"] is True


def test_contract_global_sheet_scope_allows_only_bound_sheet(tmp_path: Path) -> None:
    contract = {
        "task_contract": {
            "workbook_mutation_scope": {
                "mode": "global_sheets",
                "target_sheets": ["Summary"],
            }
        }
    }

    allowed = _guard(
        tmp_path,
        FULL_REWRITE_SCRIPT,
        task_objective="Refresh the supplied output.",
        workbook_task_contract=contract,
    )
    blocked = _guard(
        tmp_path,
        FULL_REWRITE_SCRIPT,
        task_objective="Refresh the supplied output.",
        workbook_task_contract={
            "workbook_mutation_scope": {
                "mode": "global_sheets",
                "target_sheets": ["Other"],
            }
        },
    )

    assert allowed["valid"] is True
    assert blocked["valid"] is False


def test_ir_global_sheet_scope_allows_bound_sheet(tmp_path: Path) -> None:
    report = _guard(
        tmp_path,
        FULL_REWRITE_SCRIPT,
        task_objective="Refresh the supplied output.",
        tabular_ir={
            "nodes": [
                {
                    "parameters": {
                        "workbook_mutation_scope": {
                            "mode": "global_sheets",
                            "target_sheets": ["Summary"],
                        }
                    }
                }
            ]
        },
    )

    assert report["valid"] is True


def test_global_workbook_scope_allows_any_bound_existing_sheet(tmp_path: Path) -> None:
    report = _guard(
        tmp_path,
        FULL_REWRITE_SCRIPT,
        task_objective="Rebuild the whole workbook from the supplied source.",
    )

    assert report["valid"] is True


def test_unbound_whole_sheet_wording_remains_blocked(tmp_path: Path) -> None:
    report = _guard(
        tmp_path,
        FULL_REWRITE_SCRIPT,
        task_objective="Replace the entire worksheet with the supplied rows.",
    )

    assert report["valid"] is False


def test_local_value_replacement_wording_does_not_grant_global_sheet_scope(tmp_path: Path) -> None:
    report = _guard(
        tmp_path,
        FULL_REWRITE_SCRIPT,
        task_objective="Replace values in the 'Summary' worksheet for rows 2 through 5.",
    )

    assert report["valid"] is False


def test_global_scope_does_not_allow_saving_data_only_workbook(tmp_path: Path) -> None:
    report = _guard(
        tmp_path,
        "from openpyxl import load_workbook\n"
        "wb = load_workbook('input.xlsx', data_only=True)\n"
        "wb.save('output.xlsx')\n",
        task_objective="Rebuild the whole workbook from the supplied source.",
    )

    assert report["valid"] is False
    assert report["issues"][0]["code"] == "data_only_workbook_saved"


def test_blocks_keyword_full_existing_column_clear_followed_by_cell_writes(tmp_path: Path) -> None:
    report = _guard(
        tmp_path,
        "import openpyxl\n"
        "book = openpyxl.load_workbook('input.xlsx')\n"
        "target = book['Model']\n"
        "target.delete_cols(idx=1, amount=target.max_column)\n"
        "target.cell(row=1, column=1, value='rebuilt')\n"
        "book.save('output.xlsx')\n",
    )

    assert report["valid"] is False
    assert "target.delete_cols" in report["issues"][0]["detected_operations"]


def test_allows_targeted_row_deletion(tmp_path: Path) -> None:
    report = _guard(
        tmp_path,
        "from openpyxl import load_workbook\n"
        "wb = load_workbook('input.xlsx')\n"
        "ws = wb['Data']\n"
        "ws.delete_rows(10, 2)\n"
        "ws['A10'] = 'updated'\n"
        "wb.save('output.xlsx')\n",
    )

    assert report["valid"] is True


def test_allows_resetting_a_newly_created_output_sheet(tmp_path: Path) -> None:
    report = _guard(
        tmp_path,
        "from openpyxl import load_workbook\n"
        "wb = load_workbook('input.xlsx')\n"
        "result = wb.create_sheet('Result')\n"
        "result.delete_rows(1, result.max_row)\n"
        "result.append(['value'])\n"
        "wb.save('output.xlsx')\n",
    )

    assert report["valid"] is True


def test_allows_reassigned_handle_that_now_points_to_new_sheet(tmp_path: Path) -> None:
    report = _guard(
        tmp_path,
        "from openpyxl import load_workbook\n"
        "wb = load_workbook('input.xlsx')\n"
        "ws = wb['Source']\n"
        "ws = wb.create_sheet('Result')\n"
        "ws.delete_rows(1, ws.max_row)\n"
        "ws.append(['value'])\n"
        "wb.save('output.xlsx')\n",
    )

    assert report["valid"] is True


def test_allows_full_delete_without_value_rebuild(tmp_path: Path) -> None:
    report = _guard(
        tmp_path,
        "from openpyxl import load_workbook\n"
        "wb = load_workbook('input.xlsx')\n"
        "ws = wb['Obsolete']\n"
        "ws.delete_rows(1, ws.max_row)\n"
        "wb.save('output.xlsx')\n",
    )

    assert report["valid"] is True
