from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest

from tableflow.visualization.service import (
    VisualizationError,
    _normalize_columns,
    render_chart,
)


def test_bar_with_same_x_and_y_falls_back_to_counts(tmp_path) -> None:
    source = tmp_path / "sample.csv"
    pd.DataFrame({"id": [1, 1, 2], "value": [10, 20, 30]}).to_csv(
        source, index=False
    )

    result = render_chart(
        source,
        output_dir=tmp_path / "output",
        chart_type="bar",
        x="id",
        y="id",
    )

    spec = json.loads(Path(result["spec_path"]).read_text(encoding="utf-8"))
    assert spec["x"] == "id"
    assert spec["y"] is None
    assert spec["data"] == [
        {"category": "1", "value": 2.0},
        {"category": "2", "value": 1.0},
    ]


def test_line_with_same_x_and_y_returns_readable_validation_error(tmp_path) -> None:
    source = tmp_path / "sample.csv"
    pd.DataFrame({"id": [1, 2, 3], "value": [10, 20, 30]}).to_csv(
        source, index=False
    )

    with pytest.raises(VisualizationError, match="X 轴和 Y 轴不能使用同一列"):
        render_chart(
            source,
            output_dir=tmp_path / "output",
            chart_type="line",
            x="id",
            y="id",
        )


def test_duplicate_source_column_names_are_made_unique() -> None:
    frame = pd.DataFrame([[1, 2, 3]], columns=["id", "id", "id (2)"])

    normalized = _normalize_columns(frame)

    assert normalized.columns.tolist() == ["id", "id (3)", "id (2)"]
    assert normalized.columns.is_unique
