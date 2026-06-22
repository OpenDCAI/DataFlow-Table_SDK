"""In-process MCP server exposing the insight tool whitelist.

Tools are intentionally narrow: each one is a sandboxed read/compute primitive
that the orchestrator and sub-agents can compose. No arbitrary code execution.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional

import pandas as pd

from claude_agent_sdk import create_sdk_mcp_server, tool

from ..config import (
    DESCRIBE_SAMPLE_ROWS,
    PANDAS_QUERY_ROW_CAP,
    TEXT_FILE_MAX_CHARS,
)
from ..utils.data_reader import (
    classify_path,
    list_inputs,
    resolve_flag_dir,
    split_by_category,
)
from .vision import describe_image as _describe_image
from .vision import extract_image_table_markdown as _extract_image_table
from .chart_tools import CHART_TOOLS
from .citation import cite_evidence_tool

logger = logging.getLogger(__name__)


def _ok(text: str) -> Dict[str, Any]:
    return {"content": [{"type": "text", "text": text}]}


def _err(text: str) -> Dict[str, Any]:
    return {"content": [{"type": "text", "text": f"ERROR: {text}"}], "isError": True}


def _safe_path(path: str) -> Optional[Path]:
    if not path:
        return None
    p = Path(path).expanduser()
    if not p.exists():
        return None
    return p


def _load_table(path: str, sheet: Optional[str] = None) -> Optional[pd.DataFrame]:
    p = _safe_path(path)
    if p is None:
        return None
    ext = p.suffix.lower()
    try:
        if ext == ".csv":
            return pd.read_csv(p)
        if ext in (".xlsx", ".xls"):
            return pd.read_excel(p, sheet_name=sheet or 0)
        if ext == ".json":
            try:
                return pd.read_json(p)
            except ValueError:
                with open(p, "r", encoding="utf-8") as fh:
                    payload = json.load(fh)
                if isinstance(payload, list):
                    return pd.json_normalize(payload)
                if isinstance(payload, dict):
                    for v in payload.values():
                        if isinstance(v, list):
                            return pd.json_normalize(v)
                    return pd.json_normalize([payload])
        if ext in (".jsonl", ".ndjson"):
            return pd.read_json(p, lines=True)
        if ext == ".parquet":
            return pd.read_parquet(p)
    except Exception as exc:
        logger.warning("load_table failed for %s: %s", path, exc)
        return None
    return None


def _df_summary(df: pd.DataFrame) -> Dict[str, Any]:
    cols: List[Dict[str, Any]] = []
    for c in df.columns:
        s = df[c]
        col: Dict[str, Any] = {
            "name": str(c),
            "dtype": str(s.dtype),
            "non_null": int(s.notna().sum()),
            "unique": int(s.nunique(dropna=True)) if len(df) else 0,
        }
        if pd.api.types.is_numeric_dtype(s):
            try:
                col["min"] = float(s.min())
                col["max"] = float(s.max())
                col["mean"] = float(s.mean())
            except Exception:
                pass
        else:
            try:
                col["sample_values"] = [
                    str(v) for v in s.dropna().astype(str).head(3).tolist()
                ]
            except Exception:
                pass
        cols.append(col)
    return {
        "rows": int(len(df)),
        "columns": cols,
        "head": df.head(DESCRIBE_SAMPLE_ROWS).astype(str).to_dict(orient="records"),
    }


@tool(
    "list_flag_inputs",
    "List all input files in a flag folder, classified as tabular/sqlite/text/image.",
    {"folder": str},
)
async def list_flag_inputs(args: Dict[str, Any]) -> Dict[str, Any]:
    folder = args.get("folder", "")
    items = list_inputs(folder)
    if not items:
        return _err(f"no input files under {folder}")
    payload = {
        "folder": str(resolve_flag_dir(folder)),
        "by_category": {
            k: [it.to_dict() for it in v]
            for k, v in split_by_category(items).items()
        },
    }
    return _ok(json.dumps(payload, ensure_ascii=False, indent=2))


@tool(
    "describe_table",
    "Return rows, dtypes, and a small head sample for a tabular file.",
    {"path": str, "sheet": str},
)
async def describe_table(args: Dict[str, Any]) -> Dict[str, Any]:
    path = args.get("path", "")
    sheet = args.get("sheet") or None
    df = _load_table(path, sheet)
    if df is None:
        return _err(f"cannot load table: {path}")
    return _ok(json.dumps(_df_summary(df), ensure_ascii=False, default=str))


@tool(
    "list_columns",
    "Return only column names + dtypes for a tabular file.",
    {"path": str, "sheet": str},
)
async def list_columns(args: Dict[str, Any]) -> Dict[str, Any]:
    path = args.get("path", "")
    sheet = args.get("sheet") or None
    df = _load_table(path, sheet)
    if df is None:
        return _err(f"cannot load table: {path}")
    cols = [{"name": str(c), "dtype": str(df[c].dtype)} for c in df.columns]
    return _ok(json.dumps({"columns": cols, "rows": int(len(df))}, ensure_ascii=False))


@tool(
    "pandas_query",
    "Run a pandas DataFrame.query expression on a tabular file. Returns up to "
    f"{PANDAS_QUERY_ROW_CAP} matching rows.",
    {"path": str, "expr": str, "columns": str, "limit": int},
)
async def pandas_query(args: Dict[str, Any]) -> Dict[str, Any]:
    df = _load_table(args.get("path", ""))
    if df is None:
        return _err("cannot load table")
    expr = (args.get("expr") or "").strip()
    try:
        out = df.query(expr) if expr else df
    except Exception as exc:
        return _err(f"query failed: {exc}")
    cols_arg = (args.get("columns") or "").strip()
    if cols_arg:
        wanted = [c.strip() for c in cols_arg.split(",") if c.strip()]
        keep = [c for c in wanted if c in out.columns]
        if keep:
            out = out[keep]
    try:
        limit = int(args.get("limit") or PANDAS_QUERY_ROW_CAP)
    except Exception:
        limit = PANDAS_QUERY_ROW_CAP
    limit = max(1, min(limit, PANDAS_QUERY_ROW_CAP))
    truncated = bool(len(out) > limit)
    sample = out.head(limit).astype(str).to_dict(orient="records")
    return _ok(
        json.dumps(
            {"rows_matched": int(len(out)), "truncated": truncated, "rows": sample},
            ensure_ascii=False,
        )
    )


@tool(
    "groupby_agg",
    "Group a tabular file by one or more keys and aggregate a numeric column.",
    {"path": str, "by": str, "value": str, "agg": str, "limit": int},
)
async def groupby_agg(args: Dict[str, Any]) -> Dict[str, Any]:
    df = _load_table(args.get("path", ""))
    if df is None:
        return _err("cannot load table")
    by_raw = (args.get("by") or "").strip()
    keys = [c.strip() for c in by_raw.split(",") if c.strip()]
    value = (args.get("value") or "").strip()
    agg = (args.get("agg") or "sum").strip().lower()
    if not keys or not value or value not in df.columns:
        return _err("by and value column are required")
    if agg not in {"sum", "mean", "median", "min", "max", "count", "nunique"}:
        return _err(f"unsupported agg: {agg}")
    try:
        if agg == "count":
            grouped = df.groupby(keys, dropna=False)[value].count()
        elif agg == "nunique":
            grouped = df.groupby(keys, dropna=False)[value].nunique()
        else:
            grouped = df.groupby(keys, dropna=False)[value].agg(agg)
        grouped = grouped.reset_index().rename(columns={value: f"{agg}_{value}"})
    except Exception as exc:
        return _err(f"groupby failed: {exc}")
    try:
        limit = int(args.get("limit") or 200)
    except Exception:
        limit = 200
    sample = grouped.head(limit).astype(str).to_dict(orient="records")
    return _ok(
        json.dumps(
            {"groups": int(len(grouped)), "rows": sample}, ensure_ascii=False
        )
    )


@tool(
    "value_counts",
    "Return value counts for a column.",
    {"path": str, "column": str, "limit": int},
)
async def value_counts(args: Dict[str, Any]) -> Dict[str, Any]:
    df = _load_table(args.get("path", ""))
    if df is None:
        return _err("cannot load table")
    col = args.get("column") or ""
    if col not in df.columns:
        return _err(f"missing column: {col}")
    try:
        limit = int(args.get("limit") or 50)
    except Exception:
        limit = 50
    vc = df[col].value_counts(dropna=False).head(limit)
    rows = [{"value": str(k), "count": int(v)} for k, v in vc.items()]
    return _ok(json.dumps({"rows": rows}, ensure_ascii=False))


@tool(
    "topk",
    "Return top-k rows after sorting by a column.",
    {"path": str, "column": str, "k": int, "ascending": bool},
)
async def topk(args: Dict[str, Any]) -> Dict[str, Any]:
    df = _load_table(args.get("path", ""))
    if df is None:
        return _err("cannot load table")
    col = args.get("column") or ""
    if col not in df.columns:
        return _err(f"missing column: {col}")
    try:
        k = int(args.get("k") or 10)
    except Exception:
        k = 10
    asc = bool(args.get("ascending"))
    try:
        out = df.sort_values(col, ascending=asc).head(max(1, k))
    except Exception as exc:
        return _err(f"sort failed: {exc}")
    rows = out.astype(str).to_dict(orient="records")
    return _ok(json.dumps({"rows": rows}, ensure_ascii=False))


@tool(
    "corr",
    "Pearson correlation matrix for numeric columns.",
    {"path": str, "columns": str},
)
async def corr(args: Dict[str, Any]) -> Dict[str, Any]:
    df = _load_table(args.get("path", ""))
    if df is None:
        return _err("cannot load table")
    cols_arg = (args.get("columns") or "").strip()
    sub = df
    if cols_arg:
        wanted = [c.strip() for c in cols_arg.split(",") if c.strip()]
        keep = [c for c in wanted if c in df.columns]
        if not keep:
            return _err("no requested column exists")
        sub = df[keep]
    sub = sub.select_dtypes(include="number")
    if sub.empty:
        return _err("no numeric columns to correlate")
    matrix = sub.corr(numeric_only=True).round(4)
    return _ok(
        json.dumps(
            {"columns": list(map(str, matrix.columns)),
             "matrix": matrix.astype(float).values.tolist()},
            ensure_ascii=False,
        )
    )


@tool(
    "time_series",
    "Aggregate a numeric column over time bins.",
    {"path": str, "time_column": str, "value": str, "freq": str, "agg": str},
)
async def time_series(args: Dict[str, Any]) -> Dict[str, Any]:
    df = _load_table(args.get("path", ""))
    if df is None:
        return _err("cannot load table")
    tcol = args.get("time_column") or ""
    vcol = args.get("value") or ""
    freq = (args.get("freq") or "M").strip() or "M"
    agg = (args.get("agg") or "sum").strip().lower()
    if tcol not in df.columns or vcol not in df.columns:
        return _err("missing time_column or value column")
    try:
        ts = pd.to_datetime(df[tcol], errors="coerce")
        sub = df.assign(_ts=ts).dropna(subset=["_ts"]).set_index("_ts")
        series = sub[vcol].resample(freq).agg(agg).dropna()
    except Exception as exc:
        return _err(f"time series failed: {exc}")
    rows = [{"period": str(idx), "value": float(v)} for idx, v in series.items()]
    return _ok(json.dumps({"rows": rows, "freq": freq, "agg": agg}, ensure_ascii=False))


@tool(
    "list_sqlite_tables",
    "List tables (and row counts) inside a SQLite file.",
    {"path": str},
)
async def list_sqlite_tables(args: Dict[str, Any]) -> Dict[str, Any]:
    p = _safe_path(args.get("path", ""))
    if p is None or classify_path(str(p)) != "sqlite":
        return _err(f"not a sqlite file: {args.get('path')}")
    try:
        conn = sqlite3.connect(str(p))
        cur = conn.cursor()
        cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
        tables = [row[0] for row in cur.fetchall()]
        out = []
        for t in tables:
            try:
                cur.execute(f"SELECT COUNT(*) FROM '{t}'")
                count = int(cur.fetchone()[0])
            except Exception:
                count = -1
            out.append({"name": t, "rows": count})
        conn.close()
    except Exception as exc:
        return _err(f"sqlite open failed: {exc}")
    return _ok(json.dumps({"tables": out}, ensure_ascii=False))


@tool(
    "read_sqlite_table",
    "Read a SQLite table (or run a SELECT) and return rows as records.",
    {"path": str, "table": str, "query": str, "limit": int},
)
async def read_sqlite_table(args: Dict[str, Any]) -> Dict[str, Any]:
    p = _safe_path(args.get("path", ""))
    if p is None or classify_path(str(p)) != "sqlite":
        return _err("not a sqlite file")
    table = (args.get("table") or "").strip()
    query = (args.get("query") or "").strip()
    try:
        limit = int(args.get("limit") or 200)
    except Exception:
        limit = 200
    limit = max(1, min(limit, PANDAS_QUERY_ROW_CAP))
    try:
        conn = sqlite3.connect(str(p))
        if query:
            if not query.lower().lstrip().startswith("select"):
                conn.close()
                return _err("only SELECT queries are allowed")
            df = pd.read_sql_query(query, conn)
        elif table:
            df = pd.read_sql_query(
                f"SELECT * FROM '{table}' LIMIT {limit}", conn
            )
        else:
            conn.close()
            return _err("provide either table or query")
        conn.close()
    except Exception as exc:
        return _err(f"sqlite read failed: {exc}")
    summary = _df_summary(df.head(limit))
    return _ok(json.dumps(summary, ensure_ascii=False, default=str))


@tool(
    "read_text_file",
    "Read a text file (truncated to a configurable character budget).",
    {"path": str, "max_chars": int},
)
async def read_text_file(args: Dict[str, Any]) -> Dict[str, Any]:
    p = _safe_path(args.get("path", ""))
    if p is None:
        return _err("file not found")
    try:
        max_chars = int(args.get("max_chars") or TEXT_FILE_MAX_CHARS)
    except Exception:
        max_chars = TEXT_FILE_MAX_CHARS
    max_chars = max(256, min(max_chars, TEXT_FILE_MAX_CHARS * 4))
    try:
        with open(p, "r", encoding="utf-8", errors="replace") as fh:
            content = fh.read(max_chars + 1)
    except Exception as exc:
        return _err(f"text read failed: {exc}")
    truncated = len(content) > max_chars
    if truncated:
        content = content[:max_chars]
    return _ok(
        json.dumps(
            {"path": str(p), "truncated": truncated, "content": content},
            ensure_ascii=False,
        )
    )


@tool(
    "describe_image",
    "Describe an image (chart/figure) in Chinese using the configured vision model.",
    {"path": str},
)
async def describe_image_tool(args: Dict[str, Any]) -> Dict[str, Any]:
    p = _safe_path(args.get("path", ""))
    if p is None:
        return _err("image not found")
    desc = _describe_image(str(p))
    return _ok(json.dumps({"path": str(p), "description": desc}, ensure_ascii=False))


@tool(
    "extract_image_table",
    "Extract a tabular image into markdown. Empty when not a table.",
    {"path": str},
)
async def extract_image_table_tool(args: Dict[str, Any]) -> Dict[str, Any]:
    p = _safe_path(args.get("path", ""))
    if p is None:
        return _err("image not found")
    md = _extract_image_table(str(p))
    return _ok(json.dumps({"path": str(p), "markdown": md}, ensure_ascii=False))


@tool(
    "image_metadata",
    "Return basic image metadata (size in bytes, extension, dimensions if PIL is available).",
    {"path": str},
)
async def image_metadata(args: Dict[str, Any]) -> Dict[str, Any]:
    p = _safe_path(args.get("path", ""))
    if p is None:
        return _err("image not found")
    info: Dict[str, Any] = {
        "path": str(p),
        "size_bytes": p.stat().st_size,
        "extension": p.suffix.lower(),
    }
    try:
        from PIL import Image  # type: ignore

        with Image.open(p) as img:
            info["width"], info["height"] = img.size
            info["mode"] = img.mode
    except Exception:
        pass
    return _ok(json.dumps(info, ensure_ascii=False))


def build_insight_mcp_server():
    """Construct the in-process MCP server bundling all whitelist tools."""

    return create_sdk_mcp_server(
        name="insight",
        version="0.1.0",
        tools=[
            list_flag_inputs,
            describe_table,
            list_columns,
            pandas_query,
            groupby_agg,
            value_counts,
            topk,
            corr,
            time_series,
            list_sqlite_tables,
            read_sqlite_table,
            read_text_file,
            describe_image_tool,
            extract_image_table_tool,
            image_metadata,
            *CHART_TOOLS,
            cite_evidence_tool,
        ],
    )
