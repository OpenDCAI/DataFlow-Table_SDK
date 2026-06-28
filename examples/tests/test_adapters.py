"""Tests for the inter-stage adapters."""

from __future__ import annotations

from pathlib import Path

import pytest

from tableflow.system.stages import extraction_result_to_csv, processing_output_folder


def test_extraction_result_to_csv(tmp_path):
    result = {
        "success": True,
        "query_result_data": {
            "data": [{"a": 1, "b": "x"}, {"a": 2, "b": "y"}],
            "columns": ["a", "b"],
            "row_count": 2,
        },
    }
    csv_path = extraction_result_to_csv(result, tmp_path / "out")
    content = csv_path.read_text()
    assert "a,b" in content
    assert "1,x" in content
    assert "2,y" in content


def test_extraction_result_to_csv_no_data_raises(tmp_path):
    with pytest.raises(ValueError):
        extraction_result_to_csv({"success": True}, tmp_path)


def test_processing_output_folder_missing_raises():
    with pytest.raises(ValueError):
        processing_output_folder({"run_dir": None, "selected_attempt": None})


def test_processing_output_folder_resolves(tmp_path):
    run_dir = tmp_path / "run"
    (run_dir / "attempts" / "attempt_0" / "output").mkdir(parents=True)
    folder = processing_output_folder({"run_dir": str(run_dir), "selected_attempt": 0})
    assert folder.exists()
    assert folder.name == "output"
