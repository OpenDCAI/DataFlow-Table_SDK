from pathlib import Path

from openpyxl import Workbook

from processing_sdk_cc.internal.bench.external_offline_scorer import score_external_task, score_finch_workbook


def _write_book(path: Path, value: object) -> None:
    workbook = Workbook()
    sheet = workbook.active
    sheet["A1"] = value
    sheet["A1"].number_format = "0.00"
    workbook.save(path)


def test_finch_scorer_accepts_logically_equal_workbook(tmp_path: Path) -> None:
    task_dir = tmp_path / "T001"
    task_dir.mkdir()
    _write_book(task_dir / "gt.xlsx", 3.5)
    output = tmp_path / "result.xlsx"
    _write_book(output, 3.5)
    report = score_finch_workbook(task_dir, [str(output)])
    assert report["success"] is True
    assert report["score"] == 1.0


def test_finch_scorer_rejects_value_difference(tmp_path: Path) -> None:
    task_dir = tmp_path / "T001"
    task_dir.mkdir()
    _write_book(task_dir / "gt.xlsx", 3.5)
    output = tmp_path / "result.xlsx"
    _write_book(output, 4.5)
    report = score_finch_workbook(task_dir, [str(output)])
    assert report["success"] is False
    assert report["value_mismatch_count"] == 1


def test_external_dataset_without_oracle_is_marked_unscored(tmp_path: Path) -> None:
    report = score_external_task("mmtu_codegen", tmp_path, [])
    assert report["scored"] is False
