"""Tests for shared core helpers."""

from __future__ import annotations

import pandas as pd

from tableflow.core import load_table, profile_dataframe


def test_load_table_csv(tmp_path):
    p = tmp_path / "t.csv"
    p.write_text("a,b\n1,2\n3,4\n")
    df = load_table(str(p))
    assert df is not None
    assert list(df.columns) == ["a", "b"]
    assert len(df) == 2


def test_load_table_missing_returns_none(tmp_path):
    assert load_table(str(tmp_path / "nope.csv")) is None


def test_profile_dataframe():
    df = pd.DataFrame({"a": [1, 2, 3], "b": ["x", "y", "z"]})
    profile = profile_dataframe(df, sample_rows=2)
    assert profile["rows"] == 3
    cols = {c["name"]: c for c in profile["columns"]}
    assert cols["a"]["min"] == 1.0
    assert cols["a"]["max"] == 3.0
    assert "sample_values" in cols["b"]
