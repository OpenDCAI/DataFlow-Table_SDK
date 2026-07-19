from __future__ import annotations

import json
from pathlib import Path

import pytest
from openpyxl import Workbook, load_workbook

from processing_sdk_cc.internal.bench.spreadsheetbench_v2_adapter import (
    SPREADSHEETBENCH_V2_SUITES,
    SpreadsheetBenchV2LayoutError,
    assert_runtime_workspace_isolated,
    build_public_runtime_manifest,
    build_spreadsheetbench_v2_manifest,
    runtime_workspace_name,
    stage_runtime_task,
)


def _write_workbook(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    workbook = Workbook()
    workbook.active["A1"] = value
    workbook.save(path)


def _build_dataset(root: Path) -> Path:
    for suite in SPREADSHEETBENCH_V2_SUITES:
        suite_root = root / suite
        input_rel = "spreadsheet/case/input_files/source_input.xlsx"
        gold_rel = "spreadsheet/case/case_golden.xlsx"
        _write_workbook(suite_root / input_rel, f"public-{suite}")
        _write_workbook(suite_root / gold_rel, f"oracle-{suite}")
        record = {
            "id": "01_01" if suite != "Visualization" else "Task 1",
            "instruction": f"Complete the public {suite} workbook.",
            "spreadsheet_path": input_rel,
            "golden_response_path": gold_rel,
        }
        if suite == "Visualization":
            record.update(
                {
                    "task_id": "visualization-uuid",
                    "category": "Chart Creation",
                    "criteria": [
                        {
                            "id": 1,
                            "description": "The hidden rubric answer is 42",
                            "rubric_category": "Data Correctness",
                        }
                    ],
                }
            )
        else:
            record["answer_position"] = "'Sheet1'!A1:B10"
        suite_root.mkdir(parents=True, exist_ok=True)
        (suite_root / "dataset.json").write_text(
            json.dumps([record], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    return root


def test_manifest_separates_public_inputs_from_offline_evaluation(tmp_path: Path) -> None:
    root = _build_dataset(tmp_path / "dataset")
    manifest = build_spreadsheetbench_v2_manifest(root)

    assert len(manifest.tasks) == 4
    assert manifest.counts_by_suite() == {suite: 1 for suite in SPREADSHEETBENCH_V2_SUITES}
    assert manifest.layout_statistics() == {
        suite: {
            "task_count": 1,
            "public_input_count": 1,
            "gold_reference_count": 1,
            "answer_locator_count": 0 if suite == "Visualization" else 1,
            "evaluator_criteria_count": 1 if suite == "Visualization" else 0,
        }
        for suite in SPREADSHEETBENCH_V2_SUITES
    }
    debugging = manifest.task("Debugging/01_01")
    assert debugging.public_input_path.name == "source_input.xlsx"
    assert debugging.offline_evaluation.gold_workbook_path.name == "case_golden.xlsx"
    assert debugging.offline_evaluation.answer_locator == "'Sheet1'!A1:B10"
    assert debugging.offline_evaluation.evaluator_criteria == ()

    visualization = manifest.task("Visualization/Task 1")
    assert visualization.offline_evaluation.evaluator_task_id == "visualization-uuid"
    assert visualization.offline_evaluation.evaluator_category == "Chart Creation"
    assert visualization.offline_evaluation.answer_locator is None
    assert visualization.offline_evaluation.evaluator_criteria[0]["rubric_category"] == "Data Correctness"


def test_runtime_staging_contains_only_public_allowlisted_material(tmp_path: Path) -> None:
    manifest = build_spreadsheetbench_v2_manifest(_build_dataset(tmp_path / "dataset"))
    task = manifest.task("Visualization/Task 1")
    workspace = stage_runtime_task(task, tmp_path / "runtime")

    assert workspace.root.name == runtime_workspace_name(task)
    assert sorted(
        path.relative_to(workspace.root).as_posix()
        for path in workspace.root.rglob("*")
        if path.is_file()
    ) == ["raw/input.xlsx", "raw/instruction.txt", "task_manifest.json"]
    assert workspace.raw_dir == workspace.root / "raw"
    assert list(workspace.output_dir.iterdir()) == []
    assert load_workbook(workspace.input_workbook).active["A1"].value == "public-Visualization"

    runtime_text = workspace.instruction_file.read_text(encoding="utf-8")
    runtime_text += workspace.public_manifest_file.read_text(encoding="utf-8")
    assert "case_golden.xlsx" not in runtime_text
    assert "hidden rubric answer" not in runtime_text
    assert "Data Correctness" not in runtime_text
    assert "answer_position" not in runtime_text
    assert "source_input.xlsx" not in runtime_text
    assert "Visualization/Task 1" not in runtime_text
    assert '"suite"' not in runtime_text
    assert workspace.root.name.startswith("task-")
    assert not hasattr(workspace, "offline_evaluation")
    assert_runtime_workspace_isolated(workspace.root)


def test_public_runtime_manifest_has_no_oracle_fields(tmp_path: Path) -> None:
    task = build_spreadsheetbench_v2_manifest(_build_dataset(tmp_path / "dataset")).tasks[0]
    public_manifest = build_public_runtime_manifest(task)
    serialized = json.dumps(public_manifest, sort_keys=True).lower()

    assert public_manifest["task"]["inputs"][0]["path"] == "raw/input.xlsx"
    for forbidden in ("gold", "golden", "answer_position", "criteria", "evaluator", "expected"):
        assert forbidden not in serialized


def test_staging_refuses_to_reuse_an_existing_workspace(tmp_path: Path) -> None:
    task = build_spreadsheetbench_v2_manifest(_build_dataset(tmp_path / "dataset")).tasks[0]
    runtime_root = tmp_path / "runtime"
    first = stage_runtime_task(task, runtime_root)
    marker = first.root / "do-not-delete.txt"
    marker.write_text("owned by another run", encoding="utf-8")

    with pytest.raises(FileExistsError):
        stage_runtime_task(task, runtime_root)
    assert marker.read_text(encoding="utf-8") == "owned by another run"


def test_manifest_rejects_public_path_traversal(tmp_path: Path) -> None:
    root = _build_dataset(tmp_path / "dataset")
    dataset_path = root / "Debugging" / "dataset.json"
    records = json.loads(dataset_path.read_text(encoding="utf-8"))
    records[0]["spreadsheet_path"] = "../Financial_Model/spreadsheet/case/input_files/source_input.xlsx"
    dataset_path.write_text(json.dumps(records), encoding="utf-8")

    with pytest.raises(SpreadsheetBenchV2LayoutError, match="escapes suite root"):
        build_spreadsheetbench_v2_manifest(root)


def test_runtime_audit_rejects_added_oracle_or_evaluator_file(tmp_path: Path) -> None:
    task = build_spreadsheetbench_v2_manifest(_build_dataset(tmp_path / "dataset")).tasks[0]
    workspace = stage_runtime_task(task, tmp_path / "runtime")
    (workspace.root / "eval.py").write_text("# hidden scorer", encoding="utf-8")

    with pytest.raises(SpreadsheetBenchV2LayoutError, match="public allowlist"):
        assert_runtime_workspace_isolated(workspace.root)
