from __future__ import annotations

from pathlib import Path
from typing import Any

import pandas as pd


def profile_csv(path: str | Path, *, preview_rows: int = 5) -> dict[str, Any]:
    csv_path = Path(path)
    df = pd.read_csv(csv_path)
    return {
        "artifact_type": "csv",
        "file": csv_path.name,
        "rows": int(df.shape[0]),
        "cols": int(df.shape[1]),
        "columns": [
            {
                "name": str(column),
                "dtype": str(df[column].dtype),
                "non_null": int(df[column].notna().sum()),
                "nulls": int(df[column].isna().sum()),
                "unique": int(df[column].nunique(dropna=True)),
            }
            for column in df.columns
        ],
        "preview_csv": df.head(preview_rows).to_csv(index=False),
    }

