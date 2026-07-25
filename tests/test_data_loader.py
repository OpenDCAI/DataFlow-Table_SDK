from pathlib import Path

import pandas as pd

from tableflow.core import data_loader


def test_parquet_falls_back_to_duckdb(monkeypatch, tmp_path: Path) -> None:
    parquet_path = tmp_path / "fallback.parquet"
    expected = pd.DataFrame({"id": [1, 2], "name": ["a", "b"]})

    import duckdb

    with duckdb.connect() as conn:
        conn.register("source_df", expected)
        conn.execute(
            "COPY source_df TO ? (FORMAT PARQUET)",
            [str(parquet_path)],
        )

    def fail_pyarrow(_path: Path) -> pd.DataFrame:
        raise ValueError("simulated pyarrow incompatibility")

    monkeypatch.setattr(pd, "read_parquet", fail_pyarrow)

    actual = data_loader.load_table(parquet_path)

    assert actual is not None
    pd.testing.assert_frame_equal(actual, expected)
