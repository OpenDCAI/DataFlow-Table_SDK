from __future__ import annotations

import ast
import json
import shutil
from pathlib import Path

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font

from processing_sdk_cc.internal.bench.build_spreadsheetbench_v2_tasks import (
    assert_public_task_root_isolated,
    build_public_task_root,
    dry_run_statistics,
)
from processing_sdk_cc.internal.bench.spreadsheetbench_v2_adapter import SPREADSHEETBENCH_V2_SUITES
from processing_sdk_cc.internal.bench.spreadsheetbench_v2_offline_scorer import (
    SpreadsheetBenchV2OfflineScorer,
    public_task_id,
)


def _write_workbook(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Answer Sheet"
    sheet["A1"] = value
    sheet["B1"] = "=LEN(A1)"
    sheet["B1"].number_format = "0.00"
    sheet["B1"].font = Font(bold=True)
    workbook.save(path)


def _build_dataset(root: Path) -> Path:
    for suite in SPREADSHEETBENCH_V2_SUITES:
        suite_root = root / suite
        input_rel = "spreadsheet/case/input_files/source_input.xlsx"
        gold_rel = "spreadsheet/case/case_golden.xlsx"
        _write_workbook(suite_root / input_rel, f"public-{suite}")
        _write_workbook(suite_root / gold_rel, f"gold-{suite}")
        record: dict[str, object] = {
            "id": "case-01" if suite != "Visualization" else "chart-01",
            "instruction": f"Complete the public {suite} workbook.",
            "spreadsheet_path": input_rel,
            "golden_response_path": gold_rel,
        }
        if suite == "Visualization":
            record["criteria"] = [{"description": "hidden visualization rubric", "rubric_category": "Chart"}]
        else:
            record["answer_position"] = "'Answer Sheet'!A1:B1"
        suite_root.mkdir(parents=True, exist_ok=True)
        (suite_root / "dataset.json").write_text(json.dumps([record]), encoding="utf-8")
    return root


def test_builder_creates_public_only_standard_task_root(tmp_path: Path) -> None:
    source_root = _build_dataset(tmp_path / "official")
    output_root = tmp_path / "public_tasks"

    result = build_public_task_root(source_root, output_root)

    assert result["task_count"] == 4
    assert result["scorable_task_count"] == 3
    assert result["unscored_visualization_task_count"] == 1
    assert_public_task_root_isolated(output_root)
    task_dir = output_root / public_task_id("Debugging", "case-01")
    assert task_dir.name.startswith("task-")
    assert "debugging" not in task_dir.name.lower()
    assert "case" not in task_dir.name.lower()
    assert sorted(path.relative_to(task_dir).as_posix() for path in task_dir.rglob("*") if path.is_file()) == [
        "raw/input.xlsx",
        "task_meta.json",
    ]
    serialized = (task_dir / "task_meta.json").read_text(encoding="utf-8").lower()
    for forbidden in ("gold", "answer_position", "criteria", "evaluator", "oracle"):
        assert forbidden not in serialized


def test_dry_run_statistics_count_all_suites_without_writing_tasks(tmp_path: Path) -> None:
    source_root = _build_dataset(tmp_path / "official")

    result = dry_run_statistics(source_root)

    assert result["task_count"] == 4
    assert result["counts_by_suite"] == {suite: 1 for suite in SPREADSHEETBENCH_V2_SUITES}
    assert not (tmp_path / "public_tasks").exists()


def test_offline_scorer_compares_answer_values_formulas_and_styles(tmp_path: Path) -> None:
    source_root = _build_dataset(tmp_path / "official")
    scorer = SpreadsheetBenchV2OfflineScorer(source_root=source_root)
    task_id = public_task_id("Debugging", "case-01")
    golden = source_root / "Debugging" / "spreadsheet" / "case" / "case_golden.xlsx"
    output = tmp_path / "result.xlsx"
    shutil.copy2(golden, output)

    passing = scorer.score(task_id, [str(output)], finalized=True)

    assert passing["scored"] is True
    assert passing["success"] is True
    assert passing["score"] == 1.0
    assert "answer_position" in passing["metric_scope"]

    workbook = load_workbook(output)
    workbook["Answer Sheet"]["B1"].font = Font(bold=False)
    workbook.save(output)
    failing = scorer.score(task_id, [str(output)], finalized=True)

    assert failing["success"] is False
    assert failing["score"] == 0.0
    assert failing["style_mismatch_count"] == 1
    assert failing["value_or_formula_mismatch_count"] == 0


def test_visualization_is_unscored_without_leaking_criteria(tmp_path: Path) -> None:
    source_root = _build_dataset(tmp_path / "official")
    output = tmp_path / "result.xlsx"
    _write_workbook(output, "anything")

    report = SpreadsheetBenchV2OfflineScorer(source_root=source_root).score(
        public_task_id("Visualization", "chart-01"),
        [str(output)],
        finalized=True,
    )

    assert report["scored"] is False
    assert report["score"] is None
    assert report["evaluation_status"] == "unscored_no_trusted_evaluator"
    assert "criteria" not in json.dumps(report).lower()
    assert "hidden visualization rubric" not in json.dumps(report).lower()


def test_smoke_runner_accepts_v2_public_root_and_keeps_score_rule_empty() -> None:
    from processing_sdk_cc.internal.bench.run_benchmark_smoke import build_parser

    runner_path = Path(__file__).parents[1] / "processing_sdk_cc" / "internal" / "bench" / "run_benchmark_smoke.py"
    source = runner_path.read_text(encoding="utf-8")
    ast.parse(source)

    args = build_parser().parse_args(
        ["--dataset", "spreadsheetbench_v2", "--spreadsheetbench-v2-source-root", "official-root", "--script-replay-only"]
    )
    assert args.dataset == "spreadsheetbench_v2"
    assert args.spreadsheetbench_v2_source_root == "official-root"
    assert "spreadsheetbench_v2" in source
    assert 'score_rule="" if dataset == "spreadsheetbench_v2"' in source
    assert "spreadsheetbench_v2_source_root" in source
