from __future__ import annotations

import json
from pathlib import Path

import pytest
from openpyxl import Workbook

from tableflow_bench.processing.dataset import (
    CATEGORIES,
    DatasetLayoutError,
    assert_public_workspace,
    load_spreadsheetbench2,
    stage_public_workspace,
)


def _workbook(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    workbook = Workbook()
    workbook.active["A1"] = value
    workbook.save(path)


def _dataset(root: Path) -> Path:
    for category in CATEGORIES:
        category_root = root / category
        _workbook(category_root / "inputs" / "input.xlsx", "public")
        _workbook(category_root / "gold" / "gold.xlsx", "oracle")
        row = {
            "id": f"{category}-1",
            "instruction": "Update the workbook.",
            "spreadsheet_path": "inputs/input.xlsx",
            "golden_response_path": "gold/gold.xlsx",
        }
        if category == "Visualization":
            row["criteria"] = [{"description": "A chart is present."}]
        else:
            row["answer_position"] = "'Sheet'!A1"
        category_root.mkdir(parents=True, exist_ok=True)
        (category_root / "dataset.json").write_text(json.dumps([row]), encoding="utf-8")
    return root


def test_runtime_workspace_contains_public_material_only(tmp_path: Path) -> None:
    task = load_spreadsheetbench2(_dataset(tmp_path / "data"))[0]
    workspace = stage_public_workspace(task, tmp_path / "runtime")

    assert workspace.input_path.name == "input.xlsx"
    assert sorted(
        path.relative_to(workspace.root).as_posix()
        for path in workspace.root.rglob("*")
        if path.is_file()
    ) == ["raw/input.xlsx", "raw/instruction.txt", "task.json"]
    public_text = (workspace.root / "task.json").read_text(encoding="utf-8")
    assert task.source_id not in public_text
    assert str(task.oracle.gold_path) not in public_text
    assert task.oracle.answer_position not in public_text
    assert_public_workspace(workspace.root)


def test_dataset_rejects_path_escape(tmp_path: Path) -> None:
    root = _dataset(tmp_path / "data")
    path = root / "Debugging" / "dataset.json"
    rows = json.loads(path.read_text(encoding="utf-8"))
    rows[0]["spreadsheet_path"] = "../Template/inputs/input.xlsx"
    path.write_text(json.dumps(rows), encoding="utf-8")

    with pytest.raises(DatasetLayoutError, match="escapes"):
        load_spreadsheetbench2(root)
