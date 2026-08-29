"""Build isolated, query-result inputs for the VisEval benchmark.

VisEval stores database tables as CSV files plus a SQL visualization query.
The agent should see the result of that query, not an arbitrary first table in
the database directory. This adapter is benchmark-only and never exposes the
gold chart fields to the agent.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from typing import Any

import pandas as pd


_TABLE_REF = re.compile(r"\b(?:from|join)\s+[`\"']?([A-Za-z_][\w$]*)", re.IGNORECASE)
_BINNING = re.compile(r"^\s*BIN\s+([\w.]+)\s+BY\s+(YEAR|MONTH|WEEKDAY)\s*$", re.IGNORECASE)


def task_question(task: dict[str, Any]) -> str:
    """Return the released natural-language request without gold metadata."""
    for key in ("query", "question", "prompt", "instruction", "task", "description"):
        value = task.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    queries = task.get("nl_queries")
    if isinstance(queries, list):
        for value in queries:
            if isinstance(value, str) and value.strip():
                return value.strip()
    vis_query = task.get("vis_query")
    if isinstance(vis_query, dict):
        value = vis_query.get("VQL")
        if isinstance(value, str) and value.strip():
            return value.strip()
    return "Create the most informative chart for this table."


def _unique_columns(frame: pd.DataFrame) -> pd.DataFrame:
    frame = frame.copy()
    used: set[str] = set()
    columns: list[str] = []
    for raw in frame.columns:
        base = str(raw)
        candidate = base
        suffix = 2
        while candidate in used:
            candidate = f"{base} ({suffix})"
            suffix += 1
        used.add(candidate)
        columns.append(candidate)
    frame.columns = columns
    return frame


def _database_dir(data_root: Path, task: dict[str, Any]) -> Path:
    return data_root / "viseval_dataset" / "visEval_dataset" / "databases" / str(task.get("db_id", ""))


def _referenced_tables(sql: str, db_dir: Path) -> list[Path]:
    paths = {path.stem.lower(): path for path in db_dir.glob("*.csv")}
    names = [name.lower() for name in _TABLE_REF.findall(sql)]
    selected = [paths[name] for name in names if name in paths]
    if not selected:
        selected = sorted(paths.values())
    unique: list[Path] = []
    for path in selected:
        if path not in unique:
            unique.append(path)
    return unique


def _load_sqlite_tables(connection: sqlite3.Connection, paths: list[Path]) -> None:
    for path in paths:
        frame = _unique_columns(pd.read_csv(path, low_memory=False))
        frame.to_sql(path.stem, connection, index=False, if_exists="replace")


def _apply_binning(frame: pd.DataFrame, expression: str) -> pd.DataFrame:
    match = _BINNING.match(expression or "")
    if not match or frame.empty:
        return frame
    field, unit = match.groups()
    lookup = {str(column).lower(): str(column) for column in frame.columns}
    column = lookup.get(field.lower())
    if column is None:
        return frame
    parsed = pd.to_datetime(frame[column], errors="coerce")
    if parsed.notna().sum() == 0:
        return frame
    output = frame.copy()
    if unit.upper() == "YEAR":
        output[column] = parsed.dt.year
    elif unit.upper() == "MONTH":
        output[column] = parsed.dt.strftime("%b")
    else:
        output[column] = parsed.dt.day_name()
    return output


def materialize_task(data_root: str | Path, task: dict[str, Any], folder: str | Path) -> tuple[Path, list[Path]]:
    """Materialize a VisEval SQL result and return it before source tables."""
    data_root = Path(data_root)
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    db_dir = _database_dir(data_root, task)
    if not db_dir.is_dir():
        raise FileNotFoundError(f"VisEval database directory not found: {db_dir}")

    data_part = ((task.get("vis_query") or {}).get("data_part") or {})
    sql = str(data_part.get("sql_part") or "").strip()
    if not sql:
        raise ValueError("VisEval task does not contain a SQL visualization query")
    source_paths = _referenced_tables(sql, db_dir)
    sqlite_files = sorted(db_dir.glob("*.sqlite"))
    sqlite_path = sqlite_files[0] if sqlite_files else None
    has_sqlite_tables = False
    if sqlite_path:
        probe = sqlite3.connect(str(sqlite_path))
        try:
            has_sqlite_tables = bool(
                probe.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' LIMIT 1").fetchone()
            )
        finally:
            probe.close()
    if sqlite_path and has_sqlite_tables:
        connection = sqlite3.connect(str(sqlite_path))
        try:
            result = pd.read_sql_query(sql, connection)
        finally:
            connection.close()
    else:
        connection = sqlite3.connect(":memory:")
        try:
            _load_sqlite_tables(connection, source_paths)
            result = pd.read_sql_query(sql, connection)
        finally:
            connection.close()

    result = _apply_binning(result, str(data_part.get("binning") or ""))
    result = _unique_columns(result)
    query_path = folder / "query_result.csv"
    result.to_csv(query_path, index=False)

    linked = [query_path]
    for source in source_paths:
        target = folder / source.name
        if not target.exists():
            target.write_bytes(source.read_bytes())
        linked.append(target)
    return folder, linked
