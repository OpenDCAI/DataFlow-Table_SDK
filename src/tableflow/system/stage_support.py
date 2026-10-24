"""Source-population counting for the extraction boundary check.

Deterministic, local-I/O only: counts the primary source table (largest
SQLite table / CSV data rows) so the artifact registry can flag extracts
whose row count is far below the source population (measured failure:
task_33 extracted 989 of 12962 funds and every downstream stage then
"verified" the wrong universe).
"""

from __future__ import annotations

from typing import Any


def _source_row_count(datasource_specs: list[dict[str, Any]]) -> int | None:
    best: int | None = None
    for spec in datasource_specs:
        cfg = spec.get("connection_config") or {}
        ds_type = str(spec.get("type") or "").lower()
        try:
            if ds_type == "sqlite" and cfg.get("database_path"):
                import sqlite3 as _sqlite3

                with _sqlite3.connect(
                    f"file:{cfg['database_path']}?mode=ro", uri=True
                ) as conn:
                    tables = [
                        r[0]
                        for r in conn.execute(
                            "SELECT name FROM sqlite_master WHERE type='table' "
                            "AND name NOT LIKE 'sqlite_%'"
                        )
                    ]
                    counts = [
                        conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
                        for t in tables
                    ]
                    largest = max(counts) if counts else 0
                    best = largest if best is None else max(best, largest)
            elif ds_type == "csv" and cfg.get("file_path"):
                with open(cfg["file_path"], "r", encoding="utf-8-sig", errors="replace") as fh:
                    n = max(0, sum(1 for _ in fh) - 1)
                    best = n if best is None else max(best, n)
        except Exception:
            continue
    return best
