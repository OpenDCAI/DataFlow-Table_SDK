from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import PatternFill

from processing_sdk_cc.internal.bench.external_offline_scorer import (
    _stream_value_mismatch,
    score_external_task,
    score_finch_workbook,
)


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


def test_finch_stream_preflight_defers_close_numeric_serializations() -> None:
    expected = iter([((5, 3), "C5", ("number", "878.17100000000005"))])
    actual = iter([((5, 3), "C5", ("number", "878.171"))])

    assert _stream_value_mismatch(expected, actual) is None


def test_finch_scorer_compares_sparse_distant_cells_without_dense_expansion(tmp_path: Path) -> None:
    task_dir = tmp_path / "T001"
    task_dir.mkdir()
    golden = Workbook()
    golden.active["A500000"] = "expected"
    golden.save(task_dir / "gt.xlsx")
    actual = Workbook()
    actual.active["A500000"] = "actual"
    output = tmp_path / "result.xlsx"
    actual.save(output)

    report = score_finch_workbook(task_dir, [str(output)])

    assert report["scored"] is True
    assert report["success"] is False
    assert report["value_mismatch_count"] == 1
    assert report["mismatch_examples"][0]["cell"] == "A500000"
    assert report["fast_preflight_decisive"] is True


def test_finch_scorer_falls_through_to_exact_style_comparison(tmp_path: Path) -> None:
    task_dir = tmp_path / "T001"
    task_dir.mkdir()
    _write_book(task_dir / "gt.xlsx", 3.5)
    output = tmp_path / "result.xlsx"
    _write_book(output, 3.5)
    workbook = Workbook()
    sheet = workbook.active
    sheet["A1"] = 3.5
    sheet["A1"].number_format = "0.00"
    sheet["A1"].fill = PatternFill(fill_type="solid", fgColor="FFFF00")
    workbook.save(output)

    report = score_finch_workbook(task_dir, [str(output)])

    assert report["success"] is False
    assert report["value_mismatch_count"] == 0
    assert report["style_mismatch_count"] == 1
    assert report.get("fast_preflight_decisive") is not True


def test_finch_scorer_reports_multiple_workbooks_as_ambiguous(tmp_path: Path) -> None:
    task_dir = tmp_path / "T001"
    task_dir.mkdir()
    _write_book(task_dir / "gt.xlsx", 3.5)
    first = tmp_path / "first.xlsx"
    second = tmp_path / "second.xlsx"
    _write_book(first, 3.5)
    _write_book(second, 3.5)

    report = score_finch_workbook(task_dir, [str(first), str(second)])

    assert report["scored"] is True
    assert report["score"] == 0.0
    assert report["success"] is False
    assert report["evaluation_status"] == "scored"
    assert report["ambiguity"] is True
    assert report["failure_class"] == "output_ambiguity"
    assert report["output_candidates"] == [str(first), str(second)]


def test_finch_scorer_deduplicates_the_same_output_path(tmp_path: Path) -> None:
    task_dir = tmp_path / "T001"
    task_dir.mkdir()
    _write_book(task_dir / "gt.xlsx", 3.5)
    output = tmp_path / "result.xlsx"
    _write_book(output, 3.5)

    report = score_finch_workbook(task_dir, [str(output), str(output)])

    assert report["scored"] is True
    assert report["success"] is True


def test_finch_scorer_load_error_is_not_a_model_zero(tmp_path: Path) -> None:
    task_dir = tmp_path / "T001"
    task_dir.mkdir()
    _write_book(task_dir / "gt.xlsx", 3.5)
    output = tmp_path / "broken.xlsx"
    output.write_text("not an OOXML package", encoding="utf-8")

    report = score_finch_workbook(task_dir, [str(output)])

    assert report["scored"] is False
    assert report["score"] is None
    assert report["evaluation_status"] == "infrastructure_or_scorer_error"
    assert report["failure_class"] == "infrastructure-or-scorer-error"


def test_external_dataset_without_oracle_is_marked_unscored(tmp_path: Path) -> None:
    report = score_external_task("mmtu_codegen", tmp_path, [])
    assert report["scored"] is False
    assert report["score"] is None
