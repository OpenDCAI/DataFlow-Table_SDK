"""Unified file-based table loader for CSV, TSV, Excel, JSON, JSONL, and Parquet."""

from __future__ import annotations

import csv
import json
import inspect
import logging
from pathlib import Path
from typing import Any

import pandas as pd

from .file_types import TABULAR_SUFFIXES
from .path_utils import resolve_path

logger = logging.getLogger(__name__)


class TableReadError(ValueError):
    """A failed explicit read; no alternative encoding or dropped rows assumed."""


def list_sheets(path: str | Path, workspace_root: Path | str | None = None) -> list[str]:
    resolved = resolve_path(str(path), workspace_root=workspace_root)
    if resolved is None or resolved.suffix.lower() not in {".xlsx", ".xls"}:
        raise TableReadError("expected an accessible Excel workbook")
    try:
        with pd.ExcelFile(resolved) as workbook:
            return list(workbook.sheet_names)
    except Exception as exc:
        raise TableReadError(f"cannot enumerate worksheets: {type(exc).__name__}: {exc}") from exc


def read_table(
    path: str | Path,
    *,
    workspace_root: Path | str | None = None,
    sheet: str | int | None = None,
    encoding: str | None = None,
    separator: str | None = None,
    header_row: int = 0,
) -> pd.DataFrame:
    """Strict, auditable analysis read; retain the legacy load_table API below."""
    resolved = resolve_path(str(path), workspace_root=workspace_root)
    if resolved is None or not resolved.is_file():
        raise TableReadError("file is absent or outside the analysis workspace")
    if not isinstance(header_row, int) or isinstance(header_row, bool) or header_row < 0:
        raise TableReadError("header_row must be a nonnegative zero-based row index")
    suffix = resolved.suffix.lower()
    before = resolved.stat()
    metadata: dict[str, Any] = {
        "path": str(resolved), "size_bytes": before.st_size,
        "mtime_ns": before.st_mtime_ns, "header_row": header_row,
        "rows_dropped": 0,
    }
    try:
        if suffix in {".csv", ".tsv"}:
            delimiter = separator or ("\t" if suffix == ".tsv" else ",")
            if len(delimiter) != 1:
                raise TableReadError("separator must be exactly one character")
            codec = encoding or "utf-8-sig"
            # Validate record width before pandas can infer an index and silently
            # reinterpret malformed rows. Quoted newlines remain one CSV record.
            width, records = None, 0
            with resolved.open(encoding=codec, errors="strict", newline="") as handle:
                for record in csv.reader(handle, delimiter=delimiter, strict=True):
                    if not record:
                        continue
                    if records == header_row:
                        width = len(record)
                        names = [name for name in record if name]
                        if len(names) != len(set(names)):
                            raise TableReadError("duplicate CSV header names; choose an unambiguous header_row")
                    elif records > header_row and len(record) != width:
                        raise TableReadError(f"record {records + 1} has {len(record)} fields; expected {width}; no rows were skipped")
                    records += 1
            frame = pd.read_csv(resolved, encoding=codec, encoding_errors="strict", sep=delimiter, header=header_row, on_bad_lines="error")
            if len(frame) != max(0, records - header_row - 1):
                raise TableReadError("CSV parser row count differs from validated records; choose explicit read options")
            metadata.update(encoding=codec, separator=delimiter, parser="pandas_csv", sheet=None)
        elif suffix in {".xlsx", ".xls"}:
            if encoding or separator:
                raise TableReadError("encoding and separator apply only to CSV/TSV")
            with pd.ExcelFile(resolved) as workbook:
                selected: str | int = 0 if sheet is None or sheet == "" else sheet
                if isinstance(selected, str) and selected not in workbook.sheet_names and selected.isdigit():
                    selected = int(selected)
                if isinstance(selected, int):
                    if isinstance(selected, bool) or not 0 <= selected < len(workbook.sheet_names):
                        raise TableReadError("sheet index out of range; use list_sheets")
                    selected = workbook.sheet_names[selected]
                if selected not in workbook.sheet_names:
                    raise TableReadError(f"worksheet {selected!r} not found; use list_sheets")
                frame = pd.read_excel(workbook, sheet_name=selected, header=header_row)
            metadata.update(sheet=selected, parser="pandas_excel")
        else:
            if encoding or separator or sheet not in (None, "") or header_row:
                raise TableReadError("read options are only supported for CSV/TSV/Excel")
            frame = load_table(resolved)
            if frame is None:
                raise TableReadError("cannot read table")
            metadata.update(parser=suffix.lstrip("."), sheet=None)
    except UnicodeError as exc:
        raise TableReadError(f"decode failed with {encoding or 'utf-8-sig'}; specify encoding explicitly (for example gb18030 or cp1252)") from exc
    except TableReadError:
        raise
    except Exception as exc:
        raise TableReadError(f"{type(exc).__name__}: {exc}") from exc
    after = resolved.stat()
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise TableReadError("source changed while reading; retry from a stable snapshot")
    frame.columns = frame.columns.map(str)
    if not frame.columns.is_unique:
        raise TableReadError("duplicate columns must be disambiguated before analysis")
    metadata.update(rows_read=len(frame), columns_read=len(frame.columns))
    frame.attrs["tableflow_source"] = metadata
    return frame


def load_table(
    path: str | Path,
    sheet: str | None = None,
    workspace_root: Path | str | None = None,
) -> pd.DataFrame | None:
    """Load a tabular file into a DataFrame.

    Supports CSV, TSV, Excel (single sheet), JSON, JSONL/NDJSON, and Parquet.
    Pass workspace_root to enable workspace:// alias resolution.
    Returns None on any error rather than raising.
    """
    resolved = resolve_path(str(path), workspace_root=workspace_root)
    if resolved is None:
        logger.warning("load_table: path not found or not accessible: %s", path)
        return None

    suffix = resolved.suffix.lower()
    try:
        if suffix == ".csv":
            return pd.read_csv(resolved)
        if suffix == ".tsv":
            return pd.read_csv(resolved, sep="\t")
        if suffix in {".xlsx", ".xls"}:
            return pd.read_excel(resolved, sheet_name=sheet or 0)
        if suffix == ".json":
            return _load_json(resolved)
        if suffix in {".jsonl", ".ndjson"}:
            return pd.read_json(resolved, lines=True)
        if suffix == ".parquet":
            try:
                # DATE must not silently become TIMESTAMP when the loaded frame
                # is registered back into a SQL engine. Older pandas already
                # preserved dates and does not accept this conversion keyword.
                options = ({"to_pandas_kwargs": {"date_as_object": True}}
                           if "to_pandas_kwargs" in inspect.signature(pd.read_parquet).parameters else {})
                return pd.read_parquet(resolved, **options)
            except Exception as pandas_exc:
                # Some valid Parquet encodings are rejected by the installed
                # PyArrow version but remain readable by DuckDB.
                try:
                    import duckdb

                    with duckdb.connect() as conn:
                        return conn.execute(
                            "SELECT * FROM read_parquet(?)",
                            [str(resolved)],
                        ).fetchdf(date_as_object=True)
                except Exception:
                    raise pandas_exc
    except Exception as exc:
        logger.warning("load_table failed for %s: %s", path, exc)
        return None

    logger.warning("load_table: unsupported suffix %r for %s", suffix, path)
    return None


def _load_json(path: Path) -> pd.DataFrame | None:
    try:
        return pd.read_json(path)
    except ValueError:
        pass
    try:
        with open(path, "r", encoding="utf-8") as fh:
            payload: Any = json.load(fh)
        if isinstance(payload, list):
            return pd.json_normalize(payload)
        if isinstance(payload, dict):
            for v in payload.values():
                if isinstance(v, list):
                    return pd.json_normalize(v)
            return pd.json_normalize([payload])
    except Exception as exc:
        logger.warning("load_table JSON fallback failed for %s: %s", path, exc)
    return None


def is_tabular(path: str | Path) -> bool:
    """Return True if the file extension is a supported tabular format."""
    return Path(path).suffix.lower() in TABULAR_SUFFIXES
