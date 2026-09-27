"""In-process MCP server exposing the insight tool whitelist.

Tools are intentionally narrow, in-process read/compute primitives.
Dataset handles preserve explicitly selected read options and filters.
"""

from __future__ import annotations

import json
import asyncio
import logging
import math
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
from tableflow.core.data_loader import TableReadError, list_sheets as _list_sheets
from tableflow.core.dataframe_profiler import profile_dataframe as _shared_profile
from tableflow.core.path_utils import resolve_path
from .datasets import ACTIVE_DATASETS, DatasetSession, current_session
from .executor import DockerAnalysisExecutor, ExecutionLimit, SandboxUnavailable
from .local_executor import LocalAnalysisExecutor
from .scope import category_inventory, prepare_scope, require_scoped_inputs

logger = logging.getLogger(__name__)
_RESULT_BYTES = 32 * 1024


def _table_schema(fields: dict[str, type], required: tuple[str, ...] = ()) -> dict[str, Any]:
    types = {str: "string", int: "integer", bool: "boolean"}
    properties = {
        "path": {"type": "string", "description": "File path or dataset:// handle returned by an earlier tool in this session."},
        "sheet": {"type": ["string", "integer"], "description": "Excel sheet name (preferred) or zero-based index; omit for a dataset handle."},
        "encoding": {"type": "string", "description": "Explicit CSV/TSV encoding; default utf-8-sig. Never guessed."},
        "separator": {"type": "string", "description": "Single CSV/TSV delimiter character."},
        "header_row": {"type": "integer", "minimum": 0, "description": "Zero-based header row; default 0."},
        "where": {"type": "string", "description": "Optional pandas row filter applied before this operation."},
    }
    properties.update({name: {"type": types[kind]} for name, kind in fields.items()})
    return {"type": "object", "properties": properties, "required": ["path", *required], "additionalProperties": False}


def _records(frame: pd.DataFrame, limit: int) -> tuple[list[dict[str, Any]], bool]:
    records: list[dict[str, Any]] = []
    used = 0
    for values in frame.head(max(0, limit)).itertuples(index=False, name=None):
        record = {}
        for column, value in zip(frame.columns, values):
            if hasattr(value, "item"):
                value = value.item()
            if value is pd.NA or value is pd.NaT or isinstance(value, float) and not math.isfinite(value):
                value = None
            record[str(column)] = value
        encoded = json.dumps(record, ensure_ascii=False, default=str)
        size = len(encoded.encode("utf-8")) + 2
        if used + size > _RESULT_BYTES - 8192:
            break
        used += size
        records.append(record)
    return records, len(records) < len(frame)


def _input_metadata(dataset) -> dict[str, Any]:
    metadata = dataset.metadata()
    metadata["input_dataset_id"] = metadata.pop("dataset_id")
    metadata.pop("rows")
    return metadata


def _ok(text: str) -> Dict[str, Any]:
    if len(text.encode("utf-8")) > _RESULT_BYTES:
        return _err("result exceeds 32 KiB; select fewer columns or aggregate; the dataset itself was not truncated")
    return {"content": [{"type": "text", "text": text}]}


def _err(text: str) -> Dict[str, Any]:
    return {"content": [{"type": "text", "text": f"ERROR: {text[:2000]}"}], "is_error": True, "isError": True}


def _safe_path(path: str) -> Optional[Path]:
    """Resolve a path and return it only when it exists on disk."""
    try:
        p = resolve_path(str(path or ""), workspace_root=current_session().workspace_root)
    except Exception:
        return None
    return p if p is not None and p.exists() else None


def _df_summary(df: pd.DataFrame) -> Dict[str, Any]:
    result = _shared_profile(df.iloc[:, :40], sample_rows=DESCRIBE_SAMPLE_ROWS, include_head=True)
    result.update(columns_total=len(df.columns), columns_truncated=len(df.columns) > 40)
    # Align output: numeric columns use sample_values from shared profiler;
    # non-numeric columns keep string-cast samples to match original behaviour.
    for col in result["columns"]:
        series = df[col["name"]]
        if "mean" in col:
            col["mean"] = float(series.mean())
        if "sample_values" not in col:
            try:
                col["sample_values"] = series.dropna().astype(str).head(3).tolist()
            except Exception:
                pass
    return result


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
    "list_sheets",
    "List worksheet names before selecting an Excel sheet.",
    {"path": str},
)
async def list_sheets(args: Dict[str, Any]) -> Dict[str, Any]:
    sheets = _list_sheets(args.get("path", ""), workspace_root=current_session().workspace_root)
    return _ok(json.dumps({"sheets": sheets}, ensure_ascii=False))


@tool(
    "describe_table",
    "Open a table with explicit read options and return a dataset_id, schema and preview. Reuse the dataset_id as path in later tools.",
    _table_schema({"columns": str}),
)
async def describe_table(args: Dict[str, Any]) -> Dict[str, Any]:
    session = current_session()
    dataset = session.load(args)
    columns = [name.strip() for name in str(args.get("columns") or "").split(",") if name.strip()]
    if columns == ["*"]:
        columns = []
    dataset = session.view(dataset, columns=columns)
    return _ok(json.dumps({**_df_summary(dataset.frame), **dataset.metadata()}, ensure_ascii=False, default=str))


@tool(
    "list_columns",
    "Return only column names + dtypes for a tabular file.",
    _table_schema({"columns": str}),
)
async def list_columns(args: Dict[str, Any]) -> Dict[str, Any]:
    session = current_session()
    dataset = session.load(args)
    columns = [name.strip() for name in str(args.get("columns") or "").split(",") if name.strip()]
    if columns == ["*"]:
        columns = []
    dataset = session.view(dataset, columns=columns)
    df = dataset.frame
    cols = [{"name": str(c), "dtype": str(df[c].dtype)} for c in df.columns]
    return _ok(json.dumps({"columns": cols, **dataset.metadata()}, ensure_ascii=False))


@tool(
    "pandas_query",
    "Filter/project rows (not arbitrary Python). Returns a bounded preview and a dataset_id for ALL matching rows; pass that handle to aggregation tools.",
    _table_schema({"expr": str, "columns": str, "limit": int}),
)
async def pandas_query(args: Dict[str, Any]) -> Dict[str, Any]:
    session = current_session()
    dataset = session.load(args)
    expr = (args.get("expr") or "").strip()
    cols_arg = (args.get("columns") or "").strip()
    wanted = [c.strip() for c in cols_arg.split(",") if c.strip()] if cols_arg != "*" else []
    dataset = session.view(dataset, where=expr, columns=wanted)
    out = dataset.frame
    try:
        limit = int(args.get("limit") or PANDAS_QUERY_ROW_CAP)
    except Exception:
        limit = PANDAS_QUERY_ROW_CAP
    limit = max(1, min(limit, PANDAS_QUERY_ROW_CAP))
    sample, truncated = _records(out, limit)
    return _ok(
        json.dumps(
            {**dataset.metadata(), "rows_matched": int(len(out)), "truncated": truncated, "rows": sample},
            ensure_ascii=False, default=str,
        )
    )


@tool(
    "groupby_agg",
    "Aggregate ALL rows of the file or dataset_id, optionally filtered by where. by is comma-separated existing columns.",
    _table_schema({"by": str, "value": str, "agg": str, "limit": int}, ("by", "value")),
)
async def groupby_agg(args: Dict[str, Any]) -> Dict[str, Any]:
    dataset = current_session().load(args)
    df = dataset.frame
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
        grouped = grouped.reset_index(name=f"{agg}_{value}")
    except Exception as exc:
        return _err(f"groupby failed: {exc}")
    try:
        limit = int(args.get("limit") or 200)
    except Exception:
        limit = 200
    sample, truncated = _records(grouped, limit)
    return _ok(
        json.dumps(
            {**_input_metadata(dataset), "rows_input": len(df), "groups": int(len(grouped)), "rows": sample, "truncated": truncated}, ensure_ascii=False, default=str,
        )
    )


@tool(
    "value_counts",
    "Return value counts for a column.",
    _table_schema({"column": str, "limit": int}, ("column",)),
)
async def value_counts(args: Dict[str, Any]) -> Dict[str, Any]:
    dataset = current_session().load(args)
    df = dataset.frame
    col = args.get("column") or ""
    if col not in df.columns:
        return _err(f"missing column: {col}")
    try:
        limit = int(args.get("limit") or 50)
    except Exception:
        limit = 50
    vc = df[col].value_counts(dropna=False)
    table = pd.DataFrame({"value": [str(k) for k in vc.index], "count": vc.values})
    rows, truncated = _records(table, limit)
    return _ok(json.dumps({**_input_metadata(dataset), "rows_input": len(df), "rows": rows, "truncated": truncated}, ensure_ascii=False, default=str))


@tool(
    "topk",
    "Return top-k rows after sorting by a column.",
    _table_schema({"column": str, "k": int, "ascending": bool}, ("column",)),
)
async def topk(args: Dict[str, Any]) -> Dict[str, Any]:
    dataset = current_session().load(args)
    df = dataset.frame
    col = args.get("column") or ""
    if col not in df.columns:
        return _err(f"missing column: {col}")
    try:
        k = int(args.get("k") or 10)
    except Exception:
        k = 10
    asc = args.get("ascending", False)
    if isinstance(asc, str):
        if asc.lower() not in {"true", "false"}:
            return _err("ascending must be true or false")
        asc = asc.lower() == "true"
    try:
        out = df.sort_values(col, ascending=asc).head(max(1, k))
    except Exception as exc:
        return _err(f"sort failed: {exc}")
    rows, truncated = _records(out, len(out))
    return _ok(json.dumps({**_input_metadata(dataset), "rows_input": len(df), "rows": rows, "truncated": truncated}, ensure_ascii=False, default=str))


@tool(
    "corr",
    "Pearson correlation matrix for numeric columns.",
    _table_schema({"columns": str}),
)
async def corr(args: Dict[str, Any]) -> Dict[str, Any]:
    dataset = current_session().load(args)
    df = dataset.frame
    cols_arg = (args.get("columns") or "").strip()
    sub = df
    if cols_arg:
        wanted = [c.strip() for c in cols_arg.split(",") if c.strip()]
        if any(c not in df.columns for c in wanted):
            return _err("one or more requested columns do not exist")
        sub = df[wanted]
    sub = sub.select_dtypes(include="number")
    if sub.empty:
        return _err("no numeric columns to correlate")
    matrix = sub.corr(numeric_only=True)
    return _ok(
        json.dumps(
            {**_input_metadata(dataset), "rows_input": len(df), "columns": list(map(str, matrix.columns)),
             "matrix": matrix.astype(object).where(pd.notna(matrix), None).values.tolist()},
            ensure_ascii=False,
        )
    )


@tool(
    "time_series",
    "Aggregate a numeric column over time bins.",
    _table_schema({"time_column": str, "value": str, "freq": str, "agg": str}, ("time_column", "value")),
)
async def time_series(args: Dict[str, Any]) -> Dict[str, Any]:
    dataset = current_session().load(args)
    df = dataset.frame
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
    table = pd.DataFrame({"period": [str(idx) for idx in series.index], "value": series.values})
    rows, truncated = _records(table, len(table))
    return _ok(json.dumps({**_input_metadata(dataset), "rows_input": len(df), "invalid_time_rows": int(ts.isna().sum()), "rows": rows, "freq": freq, "agg": agg, "truncated": truncated}, ensure_ascii=False, default=str))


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
        conn = sqlite3.connect(p.as_uri() + "?mode=ro", uri=True)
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
        conn = sqlite3.connect(p.as_uri() + "?mode=ro", uri=True)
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


def build_insight_mcp_server(
    allowed_tools: Optional[List[str]] = None, *, workspace_root: str | Path | None = None,
    executor: DockerAnalysisExecutor | LocalAnalysisExecutor | None = None,
    compact: bool = False,
    scope_required: bool = False,
):
    """Construct an MCP server containing only route-relevant tools.

    Reducing the advertised tool menu improves selection accuracy and prompt
    size.  ``allowed_tools`` accepts the SDK-qualified names used by callers.
    """

    core_tools = {
        "list_flag_inputs": list_flag_inputs,
        "describe_table": describe_table,
        "list_columns": list_columns,
        "list_sheets": list_sheets,
        "pandas_query": pandas_query,
        "groupby_agg": groupby_agg,
        "value_counts": value_counts,
        "topk": topk,
        "corr": corr,
        "time_series": time_series,
        "list_sqlite_tables": list_sqlite_tables,
        "read_sqlite_table": read_sqlite_table,
        "read_text_file": read_text_file,
        "describe_image": describe_image_tool,
        "extract_image_table": extract_image_table_tool,
        "image_metadata": image_metadata,
    }
    if executor is not None:
        @tool(
            "execute_analysis",
            "Execute Python on selected dataset snapshots. "
            "tables[name] is a full pandas DataFrame; df is available for a single input. "
            "Use pandas/numpy/scipy/sklearn and assign JSON-compatible metrics to result. "
            "Only use the supplied tables; do not access network or other host files. On code errors use "
            "the returned traceback to correct the next call within the configured call budget.",
            {"type": "object", "properties": {
                "code": {"type": "string", "minLength": 1, "maxLength": 32768},
                "datasets": {"type": "object", "minProperties": 1, "maxProperties": 8,
                             "additionalProperties": {"type": "string", "pattern": "^dataset://"}},
            }, "required": ["code", "datasets"], "additionalProperties": False},
        )
        async def execute_analysis(args):
            try:
                scopes = require_scoped_inputs(current_session(), args["datasets"]) if scope_required else None
                result = await asyncio.to_thread(executor.execute, current_session(), args["code"], args["datasets"])
            except (ExecutionLimit, SandboxUnavailable) as exc:
                return _err(f"{type(exc).__name__}: {exc}")
            if not result["ok"]:
                return {"content": [{"type": "text", "text": "ERROR: analysis execution failed\n" + json.dumps(result, ensure_ascii=False)}],
                        "is_error": True, "isError": True}
            if scopes is not None:
                result = {**result, "analysis_scopes": scopes,
                          "coverage_reminder": "Before finalizing, cover the planned questions using these computed results. Missing comparisons need one targeted calculation, not a generic second report or invented interpretation."}
            if compact and result.get("stdout"):
                try:
                    duplicate = json.dumps(json.loads(result["stdout"]), sort_keys=True) == json.dumps(result.get("result"), sort_keys=True)
                except (ValueError, TypeError):
                    duplicate = False
                if duplicate:
                    # Suppress only an exact structured duplicate. Additional
                    # stdout evidence and all normalization warnings are kept.
                    result = {**result, "stdout": "", "stdout_in_artifact": True}
            return _ok(json.dumps(result, ensure_ascii=False))
        core_tools["execute_analysis"] = execute_analysis
    if scope_required:
        @tool("prepare_analysis",
              "Declare user-question facets and population BEFORE execute_analysis. Applies filters to full dataset handles and reports actual retained rows/categories. Use one call for related tables; an empty where explicitly keeps the full table. This declaration does not independently verify question semantics.",
              {"type": "object", "additionalProperties": False, "required": ["population", "questions", "datasets"], "properties": {
                  "population": {"type": "string", "minLength": 1, "maxLength": 600},
                  "questions": {"type": "array", "minItems": 1, "maxItems": 8, "items": {"type": "string", "minLength": 1, "maxLength": 600}},
                  "datasets": {"type": "array", "minItems": 1, "maxItems": 8, "items": {
                      "type": "object", "additionalProperties": False, "required": ["path", "where", "dimensions"], "properties": {
                          "path": {"type": "string", "pattern": "^dataset://"}, "where": {"type": "string", "maxLength": 2000},
                          "dimensions": {"type": "array", "maxItems": 6, "items": {"type": "string"}}}}}}})
        async def prepare_analysis(args):
            return _ok(json.dumps(prepare_scope(current_session(), args), ensure_ascii=False, default=str))
        core_tools["prepare_analysis"] = prepare_analysis
    if allowed_tools is None:
        selected = [*core_tools.values(), *CHART_TOOLS, cite_evidence_tool]
    else:
        short_names = {
            name.rsplit("__", 1)[-1]
            for name in allowed_tools
            if name.startswith("mcp__insight__")
        }
        selected = [tool_obj for name, tool_obj in core_tools.items() if name in short_names]

    session = DatasetSession(workspace_root)

    def bind(definition):
        async def handler(args):
            token = ACTIVE_DATASETS.set(session)
            try:
                if compact and definition.name in {"pandas_query", "groupby_agg", "value_counts", "time_series"}:
                    args = {**args}
                    if args.get("limit") is None:
                        args["limit"] = 10 if definition.name == "pandas_query" else 30
                response = await definition.handler(args)
                if scope_required and definition.name == "describe_table" and not response.get("isError"):
                    value = json.loads(response["content"][0]["text"])
                    dataset = session.load({"path": value["dataset_id"]})
                    value["category_inventory"] = category_inventory(dataset.frame)
                    value["scope_next_step"] = "Match user geography/time/population to actual columns and levels, then call prepare_analysis. A sample row is not proof the whole table has that scope."
                    candidate = _ok(json.dumps(value, ensure_ascii=False, default=str))
                    if not candidate.get("isError"):
                        response = candidate
                return response
            except (TableReadError, ValueError, KeyError, TypeError) as exc:
                return _err(f"{type(exc).__name__}: {exc}")
            finally:
                ACTIVE_DATASETS.reset(token)
        return tool(definition.name, definition.description, definition.input_schema, annotations=definition.annotations)(handler)

    return create_sdk_mcp_server(
        name="insight",
        version="0.1.0",
        tools=[bind(definition) for definition in selected],
    )
