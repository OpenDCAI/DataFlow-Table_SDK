"""FastAPI application for the TableFlow chat web UI.

Endpoints (all under /api):
    POST /sessions                         create a session
    POST /sessions/{sid}/files             upload files (multipart)
    GET  /sessions/{sid}/files             list uploaded files
    POST /sessions/{sid}/chat              start a router run, returns run_id
    GET  /sessions/{sid}/runs/{rid}/stream SSE progress + result
    GET  /sessions/{sid}/artifacts         list downloadable products
    GET  /sessions/{sid}/download          download one product

SECURITY: this is a single-user LOCAL tool. There is no auth. Do not expose it
to the public internet. CORS is restricted to localhost dev origins.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import re
import shutil
import zipfile
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from sse_starlette.sse import EventSourceResponse

from tableflow.core.naming import new_artifact_name, new_run_dir_name

from . import files as file_utils
from . import streaming
from .schemas import (
    ArtifactInfo,
    ArtifactListResponse,
    ArtifactPreview,
    AnalysisResumeRequest,
    ChartRecommendation,
    ChartRequest,
    ChartResponse,
    ChatRequest,
    ChatResponse,
    ConversationHistoryResponse,
    ConversationMessageResponse,
    DataPreview,
    FileInfo,
    FileListResponse,
    SessionInfo,
    SessionListResponse,
    SessionStateRequest,
    SessionStateResponse,
    SessionSummary,
    UploadResponse,
)
from .session import RunState, Session, store

logger = logging.getLogger("tableflow.webapp")

MAX_UPLOAD_BYTES = 100 * 1024 * 1024  # 100 MB per file

app = FastAPI(title="TableFlow Chat", version="0.1.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",
        "http://127.0.0.1:5173",
    ],
    allow_methods=["*"],
    allow_headers=["*"],
)


def _get_session(sid: str) -> Session:
    try:
        return store.get(sid)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"unknown session: {sid}")


# ----------------------------------------------------------------------
# Sessions
# ----------------------------------------------------------------------

@app.post("/api/sessions", response_model=SessionInfo)
async def create_session() -> SessionInfo:
    session = store.create()
    return SessionInfo(session_id=session.session_id, work_dir=str(session.work_dir))


@app.get("/api/sessions", response_model=SessionListResponse)
async def list_sessions() -> SessionListResponse:
    """List every known session, newest activity first, for the sidebar."""
    return SessionListResponse(
        sessions=[
            SessionSummary(
                session_id=s.session_id,
                title=s.derive_title(),
                created_at=s.created_at,
                updated_at=s.updated_at,
                message_count=len(s.messages),
            )
            for s in store.list()
        ]
    )


@app.get("/api/sessions/{sid}", response_model=SessionInfo)
async def get_session_info(sid: str) -> SessionInfo:
    session = _get_session(sid)
    return SessionInfo(session_id=session.session_id, work_dir=str(session.work_dir))


@app.get("/api/sessions/{sid}/state", response_model=SessionStateResponse)
async def get_session_state(sid: str) -> SessionStateResponse:
    """Return a session's persisted chat transcript so the UI can restore it."""
    session = _get_session(sid)
    return SessionStateResponse(
        session_id=session.session_id,
        title=session.derive_title(),
        created_at=session.created_at,
        updated_at=session.updated_at,
        messages=session.messages,
    )


@app.put("/api/sessions/{sid}/state", response_model=SessionStateResponse)
async def put_session_state(sid: str, req: SessionStateRequest) -> SessionStateResponse:
    """Persist the frontend's chat transcript for this session.

    The frontend owns message rendering, so it pushes the transcript here after
    each change instead of the backend trying to reconstruct it. This is what
    makes a past session reopenable after a backend restart.
    """
    session = _get_session(sid)
    # Skip the fsync when the transcript didn't change since the last persist.
    # The frontend debounces saves, but a redundant PUT (e.g. a debounced write
    # that fires with identical content) would otherwise still trigger a full
    # json.dumps(indent=2) + temp-file replace.
    if session.messages != req.messages:
        session.messages = req.messages
        session.touch()
        session.save()
    return SessionStateResponse(
        session_id=session.session_id,
        title=session.derive_title(),
        created_at=session.created_at,
        updated_at=session.updated_at,
        messages=session.messages,
    )


@app.delete("/api/sessions/{sid}")
async def delete_session(sid: str) -> dict[str, Any]:
    """Delete a session and everything under its work directory."""
    _get_session(sid)  # 404 if unknown
    store.delete(sid)
    return {"session_id": sid, "deleted": True}


@app.get("/api/sessions/{sid}/history", response_model=ConversationHistoryResponse)
async def get_conversation_history(sid: str) -> ConversationHistoryResponse:
    """Get the conversation history for a session."""
    session = _get_session(sid)
    messages = [
        ConversationMessageResponse(
            role=msg.role,
            content=msg.content,
            file_paths=msg.file_paths,
            artifact_paths=msg.artifact_paths,
        )
        for msg in session.conversation_history
    ]
    return ConversationHistoryResponse(messages=messages)


@app.delete("/api/sessions/{sid}/history")
async def clear_conversation_history(sid: str) -> dict[str, Any]:
    """Clear the conversation history for a session."""
    session = _get_session(sid)
    session.conversation_history.clear()
    return {"session_id": sid, "history_cleared": True}


@app.get("/api/sessions/{sid}/runs/{rid}/status")
async def run_status(sid: str, rid: str) -> dict[str, Any]:
    """Lightweight status probe used by the frontend to decide whether to
    reconnect a run's SSE stream after a page refresh."""
    session = _get_session(sid)
    run = session.runs.get(rid)
    if run is None:
        raise HTTPException(status_code=404, detail=f"unknown run: {rid}")
    return {"run_id": rid, "done": run.done, "error": run.error}


# ----------------------------------------------------------------------
# Files
# ----------------------------------------------------------------------

@app.post("/api/sessions/{sid}/files", response_model=UploadResponse)
async def upload_files(sid: str, files: list[UploadFile] = File(...)) -> UploadResponse:
    session = _get_session(sid)
    saved: list[FileInfo] = []
    for upload in files:
        # Use only the basename to avoid client-supplied path components.
        name = Path(upload.filename or "upload.bin").name
        dest = session.uploads_dir / name
        size = 0
        with dest.open("wb") as fh:
            while chunk := await upload.read(1024 * 1024):
                size += len(chunk)
                if size > MAX_UPLOAD_BYTES:
                    fh.close()
                    dest.unlink(missing_ok=True)
                    raise HTTPException(
                        status_code=413,
                        detail=f"{name} exceeds {MAX_UPLOAD_BYTES // (1024*1024)} MB limit",
                    )
                fh.write(chunk)
        saved.append(
            FileInfo(
                name=name,
                rel_path=dest.relative_to(session.work_dir).as_posix(),
                size_bytes=size,
                kind=file_utils.classify(dest),
            )
        )
    return UploadResponse(files=saved)


@app.get("/api/sessions/{sid}/files", response_model=FileListResponse)
async def list_uploaded(sid: str) -> FileListResponse:
    session = _get_session(sid)
    items = file_utils.list_files(session.uploads_dir, session.work_dir)
    return FileListResponse(files=[FileInfo(**i) for i in items])


@app.delete("/api/sessions/{sid}/files")
async def delete_uploaded(sid: str, path: str) -> dict:
    session = _get_session(sid)
    try:
        target = file_utils.safe_resolve(session.work_dir, path)
    except ValueError:
        raise HTTPException(status_code=400, detail="invalid path")
    if not target.is_file():
        raise HTTPException(status_code=404, detail="file not found")
    # Only allow deleting files inside uploads/
    if session.uploads_dir.resolve() not in target.parents:
        raise HTTPException(status_code=403, detail="only uploaded files can be deleted")
    target.unlink()
    return {"deleted": path}


# ----------------------------------------------------------------------
# Preview / visualization
# ----------------------------------------------------------------------

def _resolve_session_file(session: Session, rel_path: str) -> Path:
    try:
        target = file_utils.safe_resolve(session.work_dir, rel_path)
    except ValueError:
        raise HTTPException(status_code=400, detail="invalid path")
    if not target.is_file():
        raise HTTPException(status_code=404, detail="file not found")
    return target


def _artifact_from_path(session: Session, path: str | Path) -> ArtifactInfo:
    p = Path(path)
    return ArtifactInfo(
        rel_path=p.relative_to(session.work_dir).as_posix(),
        size_bytes=p.stat().st_size,
        kind=file_utils.classify(p),
    )


def _json_safe(value: Any) -> Any:
    try:
        return json.loads(json.dumps(value, ensure_ascii=False, default=str))
    except Exception:
        return str(value)


def _df_preview(
    df: Any,
    *,
    name: str,
    rel_path: str,
    kind: str,
    preview_type: str,
    sample_rows: int,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    from tableflow.core.dataframe_profiler import profile_dataframe

    df = df.copy()
    df.columns = [str(c) for c in df.columns]
    profile = _json_safe(profile_dataframe(df, sample_rows=5, include_head=False))
    head = [_json_safe(row) for row in df.head(sample_rows).to_dict(orient="records")]
    payload = {
        "name": name,
        "rel_path": rel_path,
        "kind": kind,
        "preview_type": preview_type,
        "is_tabular": True,
        "rows": int(len(df)),
        "column_count": int(len(df.columns)),
        "columns": profile.get("columns", []),
        "head": head,
        "truncated": len(df) > sample_rows,
    }
    if extra:
        payload.update(extra)
    return payload


def _json_type(value: Any) -> str:
    if isinstance(value, dict):
        return "object"
    if isinstance(value, list):
        return "array"
    if value is None:
        return "null"
    return type(value).__name__


def _json_structure(value: Any, path: str = "$", depth: int = 0) -> list[dict[str, Any]]:
    if depth > 3:
        return []
    rows: list[dict[str, Any]] = []
    if isinstance(value, dict):
        rows.append({"path": path, "type": "object", "size": len(value)})
        for key, child in list(value.items())[:10]:
            rows.extend(_json_structure(child, f"{path}.{key}", depth + 1))
    elif isinstance(value, list):
        rows.append({"path": path, "type": "array", "size": len(value)})
        if value:
            rows.extend(_json_structure(value[0], f"{path}[0]", depth + 1))
    else:
        rows.append({"path": path, "type": _json_type(value), "sample": _json_safe(value)})
    return rows[:80]


def _json_sample(value: Any, depth: int = 0) -> Any:
    if depth > 3:
        return "..."
    if isinstance(value, dict):
        return {str(k): _json_sample(v, depth + 1) for k, v in list(value.items())[:8]}
    if isinstance(value, list):
        return [_json_sample(v, depth + 1) for v in value[:2]]
    return _json_safe(value)


def _rows_from_json(value: Any, sample_rows: int) -> list[dict[str, Any]]:
    if isinstance(value, list):
        items = value[:sample_rows]
        if all(isinstance(item, dict) for item in items):
            return [_json_safe(item) for item in items]
    if isinstance(value, dict):
        for child in value.values():
            rows = _rows_from_json(child, sample_rows)
            if rows:
                return rows
    return []


def _json_file_preview(target: Path, rel_path: str, sample_rows: int) -> dict[str, Any]:
    with target.open("r", encoding="utf-8", errors="replace") as fh:
        value = json.load(fh)
    rows = _rows_from_json(value, sample_rows)
    columns = [{"name": key, "dtype": "json", "non_null": 0, "nulls": 0, "unique": 0}
               for key in (rows[0].keys() if rows else [])]
    top_size = len(value) if isinstance(value, (dict, list)) else 1
    return {
        "name": target.name,
        "rel_path": rel_path,
        "kind": "json",
        "preview_type": "json",
        "is_tabular": False,
        "rows": int(top_size),
        "column_count": len(columns),
        "columns": columns,
        "head": rows,
        "truncated": bool(rows and top_size > sample_rows),
        "json_structure": _json_structure(value),
        "json_sample": _json_sample(value),
    }


def _excel_preview(target: Path, rel_path: str, sheet: str | None, sample_rows: int) -> dict[str, Any]:
    import pandas as pd

    book = pd.ExcelFile(target)
    if not book.sheet_names:
        raise HTTPException(status_code=400, detail="Excel 文件没有可预览的 sheet")
    active = sheet if sheet in book.sheet_names else book.sheet_names[0]
    df = pd.read_excel(target, sheet_name=active)
    return _df_preview(
        df,
        name=target.name,
        rel_path=rel_path,
        kind="excel",
        preview_type="workbook",
        sample_rows=sample_rows,
        extra={
            "sheets": [{"name": name, "active": name == active} for name in book.sheet_names],
            "active_sheet": active,
        },
    )


def _sqlite_quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _sqlite_preview(target: Path, rel_path: str, table: str | None, sample_rows: int) -> dict[str, Any]:
    import sqlite3
    import pandas as pd

    with sqlite3.connect(target) as conn:
        table_rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        ).fetchall()
        names = [row[0] for row in table_rows]
        if not names:
            return {
                "name": target.name,
                "rel_path": rel_path,
                "kind": "sqlite",
                "preview_type": "sqlite",
                "is_tabular": False,
                "rows": 0,
                "column_count": 0,
                "columns": [],
                "head": [],
                "truncated": False,
                "database_tables": [],
                "message": "SQLite 文件中没有表",
            }
        active = table if table in names else names[0]
        table_meta = []
        active_count = None
        for name in names:
            try:
                count = conn.execute(f"SELECT COUNT(*) FROM {_sqlite_quote(name)}").fetchone()[0]
            except Exception:
                count = None
            if name == active:
                active_count = count
            table_meta.append({"name": name, "rows": count, "active": name == active})
        df = pd.read_sql_query(
            f"SELECT * FROM {_sqlite_quote(active)} LIMIT {max(sample_rows, 1)}",
            conn,
        )
    return _df_preview(
        df,
        name=target.name,
        rel_path=rel_path,
        kind="sqlite",
        preview_type="sqlite",
        sample_rows=sample_rows,
        extra={
            "rows": active_count if active_count is not None else int(len(df)),
            "truncated": bool(active_count is not None and active_count > sample_rows),
            "database_tables": table_meta,
            "active_table": active,
        },
    )


def _text_preview(target: Path, rel_path: str, sample_rows: int) -> dict[str, Any]:
    max_chars = 6000
    text = target.read_text(encoding="utf-8", errors="replace")
    sample = text[:max_chars]
    return {
        "name": target.name,
        "rel_path": rel_path,
        "kind": file_utils.classify(target),
        "preview_type": "text",
        "is_tabular": False,
        "rows": len(text.splitlines()),
        "column_count": 0,
        "columns": [],
        "head": [],
        "truncated": len(text) > max_chars,
        "text_sample": sample,
    }


def _chart_source_for_request(
    session: Session,
    target: Path,
    rel_path: str,
    *,
    sheet: str | None,
    table: str | None,
) -> tuple[Path, Path | None]:
    """Return a renderable tabular path, exporting sheet/table selections when needed."""
    kind = file_utils.classify(target)
    if kind == "excel" and sheet:
        import pandas as pd

        book = pd.ExcelFile(target)
        if sheet not in book.sheet_names:
            raise HTTPException(status_code=400, detail=f"Excel 文件没有 sheet：{sheet}")
        df = pd.read_excel(target, sheet_name=sheet)
        tmp_dir = session.work_dir / "visualization" / "_chart_sources"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = tmp_dir / f"{new_artifact_name(target.stem)}.csv"
        df.to_csv(tmp_path, index=False)
        return tmp_path, tmp_path
    if kind == "sqlite":
        import sqlite3
        import pandas as pd

        active = table
        with sqlite3.connect(target) as conn:
            names = [
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
                ).fetchall()
            ]
            if not names:
                raise HTTPException(status_code=400, detail="SQLite 文件中没有表")
            if active not in names:
                active = names[0]
            df = pd.read_sql_query(f"SELECT * FROM {_sqlite_quote(active)}", conn)
        tmp_dir = session.work_dir / "visualization" / "_chart_sources"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = tmp_dir / f"{new_artifact_name(target.stem)}.csv"
        df.to_csv(tmp_path, index=False)
        return tmp_path, tmp_path
    return target, None


def _build_file_preview(
    session: Session,
    target: Path,
    rel_path: str,
    *,
    sheet: str | None,
    table: str | None,
    sample_rows: int = 12,
) -> dict[str, Any]:
    from tableflow.visualization import VisualizationError, build_preview

    kind = file_utils.classify(target)
    if kind == "excel":
        return _excel_preview(target, rel_path, sheet, sample_rows)
    if kind == "json":
        return _json_file_preview(target, rel_path, sample_rows)
    if kind == "sqlite":
        return _sqlite_preview(target, rel_path, table, sample_rows)
    if kind == "image":
        return {
            "name": target.name,
            "rel_path": rel_path,
            "kind": kind,
            "preview_type": "image",
            "is_tabular": False,
            "rows": 0,
            "column_count": 0,
            "columns": [],
            "head": [],
            "truncated": False,
        }
    if kind == "text":
        return _text_preview(target, rel_path, sample_rows)
    try:
        payload = build_preview(target, workspace_root=session.work_dir, sample_rows=sample_rows)
    except VisualizationError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    payload.update({
        "rel_path": rel_path,
        "kind": kind,
        "preview_type": "table",
        "is_tabular": True,
    })
    return payload


@app.get("/api/sessions/{sid}/preview", response_model=DataPreview)
async def preview_file(
    sid: str,
    path: str = Query(...),
    sheet: str | None = Query(default=None),
    table: str | None = Query(default=None),
) -> DataPreview:
    """Return a lightweight data preview. This never generates charts."""
    session = _get_session(sid)
    target = _resolve_session_file(session, path)
    return DataPreview(**_build_file_preview(session, target, path, sheet=sheet, table=table))


@app.get(
    "/api/sessions/{sid}/visualizations/recommendations",
    response_model=list[ChartRecommendation],
)
async def chart_recommendations(
    sid: str,
    path: str = Query(...),
) -> list[ChartRecommendation]:
    """Return chart suggestions without rendering any chart artifact."""
    from tableflow.visualization import VisualizationError, recommend_charts

    session = _get_session(sid)
    target = _resolve_session_file(session, path)
    try:
        return [
            ChartRecommendation(**rec)
            for rec in recommend_charts(target, workspace_root=session.work_dir)
        ]
    except VisualizationError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/sessions/{sid}/visualizations/charts", response_model=ChartResponse)
async def create_chart(sid: str, req: ChartRequest) -> ChartResponse:
    """Render one user-selected chart and expose it as downloadable artifacts."""
    from tableflow.visualization import VisualizationError, render_chart

    session = _get_session(sid)
    target = _resolve_session_file(session, req.path)
    render_source, tmp_source = _chart_source_for_request(
        session,
        target,
        req.path,
        sheet=req.sheet,
        table=req.table,
    )
    try:
        result = render_chart(
            render_source,
            output_dir=session.work_dir / "visualization",
            workspace_root=session.work_dir,
            chart_type=req.chart_type,
            x=req.x,
            y=req.y,
            title=req.title,
            limit=req.limit,
        )
    except VisualizationError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    finally:
        if tmp_source is not None:
            tmp_source.unlink(missing_ok=True)

    return ChartResponse(
        chart_id=result["chart_id"],
        chart_type=result["chart_type"],
        title=result["title"],
        image=_artifact_from_path(session, result["image_path"]),
        spec=_artifact_from_path(session, result["spec_path"]),
    )


# ----------------------------------------------------------------------
# Chat / runs
# ----------------------------------------------------------------------

def _tabular_artifact_paths(session: Session) -> list[str]:
    """Return tabular artifacts the router can reuse in follow-up turns."""
    candidates: list[Path] = []
    for item in file_utils.list_files(session.work_dir, session.work_dir):
        kind = item["kind"]
        if kind not in ("csv", "excel", "json"):
            continue
        rel = item["rel_path"].replace("\\", "/")
        parts = rel.split("/")
        is_upload = parts[0] == "uploads"
        is_processing_output = "output" in parts
        is_extracted = parts[0] == "adapters"
        # Visualization chart specs and internal run JSON are outputs, not
        # source tables for another visualization request.
        if not (is_upload or is_processing_output or is_extracted):
            continue
        path = session.work_dir / rel
        if path.is_file():
            candidates.append(path)
    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return [str(p.resolve()) for p in candidates]


def _selected_session_files(session: Session, rel_paths: list[str]) -> list[Path]:
    selected: list[Path] = []
    for rel_path in rel_paths:
        try:
            target = file_utils.safe_resolve(session.work_dir, rel_path)
        except ValueError:
            continue
        if target.is_file() and file_utils.classify(target) in {"csv", "excel", "json"}:
            selected.append(target)
    return selected


def _task_mentions_previous_result(task: str) -> bool:
    lowered = (task or "").lower()
    return any(
        token in lowered
        for token in (
            "刚才",
            "刚刚",
            "上一步",
            "上一轮",
            "之前的结果",
            "previous result",
            "last result",
        )
    )


def _task_requires_tabular_input(task: str) -> bool:
    """Best-effort guard for requests that cannot run without table data."""
    lowered = (task or "").lower()
    return any(
        token in lowered
        for token in (
            "这个表",
            "这张表",
            "表格",
            "csv",
            "excel",
            "筛选",
            "过滤",
            "排序",
            "去重",
            "清洗",
            "分析数据",
            "分析趋势",
            "分析",
            "报告",
            "report",
            "画图",
            "图表",
            "可视化",
            "列出所有",
            "查询",
            "提取",
            "统计",
            "汇总",
            "透视",
            "pivot",
            "合并",
            "merge",
            "this table",
            "the table",
            "filter",
            "sort",
            "deduplicate",
            "clean the data",
            "analyze the data",
            "analyze",
            "chart",
            "plot",
            "visualize",
            "extract",
            "summarize",
            "statistics",
        )
    )


def _read_table(path: Path):
    import pandas as pd

    if path.suffix.lower() in {".xlsx", ".xls"}:
        return pd.read_excel(path)
    return pd.read_csv(path)


def _markdown_table(df) -> str:
    if df.empty:
        return "结果为空。"
    try:
        return df.to_markdown(index=False)
    except Exception:
        return df.to_string(index=False)


def _first_int(text: str, default: int) -> int:
    match = re.search(r"(\d+)", text or "")
    if not match:
        return default
    return max(1, int(match.group(1)))


def _detect_chart_type(task: str) -> str | None:
    """Detect chart type from natural language. Returns one of:
    bar, line, pie, scatter, area, or None if not a chart request."""
    t = (task or "").lower()
    if not any(k in t for k in ("画", "图", "chart", "plot", "可视化", "visualize")):
        return None
    if any(k in t for k in ("柱状", "条形", "bar")):
        return "bar"
    if any(k in t for k in ("折线", "趋势", "line", "趋势线")):
        return "line"
    if any(k in t for k in ("饼", "占比", "比例", "pie", "donut")):
        return "pie"
    if any(k in t for k in ("散点", "scatter", "bubble")):
        return "scatter"
    if any(k in t for k in ("面积", "area")):
        return "area"
    # Generic "画图" → default to bar
    if any(k in t for k in ("画", "plot", "draw")):
        return "bar"
    return None


def _extract_column_hints(task: str, columns: list[str]) -> tuple[str | None, str | None]:
    """Best-effort: extract x/y column names mentioned in the task."""
    x_hint: str | None = None
    y_hint: str | None = None
    for col in columns:
        if col in task:
            if not x_hint:
                x_hint = col
            elif not y_hint:
                y_hint = col
    return x_hint, y_hint


async def _visualization_fast_path(
    session: Session, req: ChatRequest, run: RunState, source: Path, chart_type: str
) -> dict[str, Any]:
    """Render a chart directly via render_echarts_visualization, skipping the
    full Claude Code router. This reduces chart generation from 2-3 minutes
    to a few seconds."""
    from tableflow.visualization import VisualizationError
    from tableflow.visualization.advanced import render_echarts_visualization

    work_output = session.work_dir / "visualization" / new_run_dir_name("visualization")
    charts_dir = work_output / "charts"
    charts_dir.mkdir(parents=True, exist_ok=True)

    run.emit({"type": "progress", "logger": "tableflow.fast_path", "line": "fast_path visualization start"})

    # Read columns for column-hint extraction
    x_hint, y_hint = None, None
    try:
        df_tmp = _read_table(source)
        x_hint, y_hint = _extract_column_hints(req.task or "", list(df_tmp.columns))
    except Exception:
        pass

    try:
        result = render_echarts_visualization(
            path=source,
            output_dir=str(charts_dir),
            chart_type=chart_type,
            x=x_hint,
            y=y_hint,
            task=req.task or "",
            workspace_root=str(session.work_dir),
        )
    except VisualizationError as exc:
        logger.warning("visualization fast path failed: %s", exc)
        return None  # type: ignore[return-value]
    except Exception as exc:
        logger.warning("visualization fast path error: %s", exc)
        return None  # type: ignore[return-value]

    # Find the generated echarts JSON file
    chart_files = list(charts_dir.glob("*.echarts.json"))
    if not chart_files:
        return None  # type: ignore[return-value]

    chart_file = chart_files[0]
    rel = chart_file.relative_to(session.work_dir).as_posix()

    # Build narrative text
    narrative = result.get("narrative", "")
    title = result.get("title", "")
    summary_parts = [f"已生成{chart_type}图表"]
    if title:
        summary_parts.append(f"**{title}**")
    if narrative:
        summary_parts.append(narrative)
    summary_parts.append(f"\n\n图表文件：`{rel}`")
    final_text = "\n\n".join(summary_parts)

    run.emit({"type": "progress", "logger": "tableflow.fast_path", "line": "fast_path visualization done"})

    return {
        "final_text": final_text,
        "tool_calls": [{"name": "fast_path_visualization", "input": {"chart_type": chart_type, "x": x_hint, "y": y_hint, "output": str(chart_file)}}],
        "stage_results": {},
        "products": {"chart_spec": str(chart_file)},
        "usage": {},
        "num_turns": 0,
        "cost_usd": 0.0,
        "error": "",
    }


async def _try_fast_chat(session: Session, req: ChatRequest, run: RunState) -> dict[str, Any] | None:
    """Handle common UI chat tasks with a lightweight model-generated code path.

    Deterministic operations (head/preview, row count, dedup, drop-null) stay
    hand-written for speed and zero ambiguity. Operations whose correct result
    depends on *understanding* column semantics (sort, filter, clean) are routed
    to ``_llm_code_fast_path``: the model generates a pandas script, it runs in
    the processing sandbox, and the artifact is archived by the caller. This
    avoids the old bug where a hardcoded ``sort_values`` on an unrelated column
    silently produced a wrong ``sort.csv``.

    Returns None when the task is not a fast-path candidate, so the caller falls
    back to the full router pipeline.
    """
    task = (req.task or "").strip()
    lowered = task.lower()
    selected = _selected_session_files(session, req.file_paths)
    # No explicit selection — fall back to the session's uploads so that
    # context-dependent requests (e.g. "给我一份报告") can still access
    # previously uploaded data. This mirrors _build_inputs' fallback and
    # prevents the fast-path guard from falsely rejecting such requests
    # when an upload is available.
    if not selected and session.uploads_dir.is_dir():
        selected = [
            f for f in sorted(session.uploads_dir.iterdir()) if f.is_file()
        ]

    # Guard: only reject when there is truly no data source (no selection
    # AND no uploads). If uploads exist, let the request proceed — either
    # the fast-path patterns match a single file, or we return None below
    # so the full router pipeline handles report generation.
    _has_uploads = (
        session.uploads_dir.is_dir()
        and any(f.is_file() for f in session.uploads_dir.iterdir())
    )
    if (
        not selected
        and not _has_uploads
        and _task_requires_tabular_input(task)
        and not _task_mentions_previous_result(task)
    ):
        return {
            "final_text": "请先在左侧勾选要处理的文件，然后再发送任务。",
            "tool_calls": [],
            "stage_results": {},
            "products": {},
            "usage": {},
            "num_turns": 0,
            "cost_usd": 0.0,
            "error": "",
        }
    if len(selected) != 1:
        return None

    source = selected[0]
    # The fast paths below (and _read_table) only understand flat tabular
    # files. Anything else — sqlite/parquet/images/documents — must go to the
    # router, whose stages handle them natively. Measured failure: a .sqlite
    # selection plus the word 排序/sort hit the sort fast path, pd.read_csv
    # choked on the binary ("Error tokenizing data... line 56, saw 8"), and
    # the error was returned as the final answer instead of falling back.
    if source.suffix.lower() not in {".csv", ".tsv", ".xlsx", ".xls"}:
        return None
    wants_head = (
        "前" in task and "行" in task
    ) or "first" in lowered or "head" in lowered or "preview" in lowered
    wants_filter = (
        "score" in lowered
        and (">= 5" in lowered or "大于等于5" in task or "大于等于 5" in task)
        and ("保存" in task or "save" in lowered or "输出" in task or "output" in lowered)
    )
    wants_clean_invalid_score = (
        "score" in lowered
        and ("缺失" in task or "not numeric" in lowered or "不是数字" in task or "invalid" in lowered)
        and ("保存" in task or "save" in lowered or "输出" in task or "output" in lowered or "清洗" in task or "clean" in lowered)
    )
    # --- New fast path patterns ---
    wants_dedup = (
        ("去重" in task or "deduplicate" in lowered or "remove duplicates" in lowered or "drop duplicates" in lowered)
    )
    wants_sort = (
        ("排序" in task or "sort by" in lowered or "sort" in lowered)
        and not wants_filter
    )
    wants_count = (
        ("多少行" in task or "多少条" in task or "行数" in task or "row count" in lowered or "how many rows" in lowered)
    )
    wants_drop_null = (
        ("删除空行" in task or "删除缺失" in task or "drop null" in lowered or "drop missing" in lowered or "dropna" in lowered)
        and not wants_clean_invalid_score
    )
    # --- Visualization fast path: skip Claude Code for direct chart requests ---
    chart_type = _detect_chart_type(task)
    if chart_type:
        return await _visualization_fast_path(session, req, run, source, chart_type)

    if not (wants_head or wants_filter or wants_clean_invalid_score or wants_dedup or wants_sort or wants_count or wants_drop_null):
        return None

    try:
        df = _read_table(source)
    except Exception as exc:
        return {
            "final_text": f"读取文件失败：{exc}",
            "tool_calls": [{"name": "fast_path_read_table", "input": {"path": str(source)}}],
            "stage_results": {},
            "products": {},
            "usage": {},
            "num_turns": 0,
            "cost_usd": 0.0,
            "error": "",
        }

    # --- Head/preview ---
    if wants_head and not wants_filter and not wants_clean_invalid_score and not wants_dedup and not wants_sort and not wants_drop_null:
        n = _first_int(task, 3)
        preview = df.head(n)
        return {
            "final_text": f"前 {n} 行如下：\n\n{_markdown_table(preview)}",
            "tool_calls": [{"name": "fast_path_head", "input": {"path": str(source), "rows": n}}],
            "stage_results": {},
            "products": {},
            "usage": {},
            "num_turns": 0,
            "cost_usd": 0.0,
            "error": "",
        }

    # --- Row count ---
    if wants_count:
        return {
            "final_text": f"该文件共有 **{len(df)}** 行，**{len(df.columns)}** 列。",
            "tool_calls": [{"name": "fast_path_count", "input": {"path": str(source), "rows": len(df), "cols": len(df.columns)}}],
            "stage_results": {},
            "products": {},
            "usage": {},
            "num_turns": 0,
            "cost_usd": 0.0,
            "error": "",
        }

    # --- Deduplication ---
    if wants_dedup:
        before = len(df)
        result_df = df.drop_duplicates()
        after = len(result_df)
        if before == after:
            return {
                "final_text": f"文件中没有重复行（共 {after} 行），无需去重。",
                "tool_calls": [{"name": "fast_path_dedup", "input": {"path": str(source), "before": before, "after": after}}],
                "stage_results": {},
                "products": {},
                "usage": {},
                "num_turns": 0,
                "cost_usd": 0.0,
                "error": "",
            }
        work_output = session.work_dir / "output" / new_run_dir_name("dedup")
        work_output.mkdir(parents=True, exist_ok=True)
        out_path = work_output / "dedup.csv"
        result_df.to_csv(out_path, index=False)
        rel = out_path.relative_to(session.work_dir).as_posix()
        return {
            "final_text": f"已去重：从 {before} 行减少到 {after} 行（删除 {before - after} 条重复记录）。\n\n结果文件：`{rel}`\n\n预览：\n\n{_markdown_table(result_df.head(10))}",
            "tool_calls": [{"name": "fast_path_dedup", "input": {"path": str(source), "output": str(out_path), "before": before, "after": after}}],
            "stage_results": {},
            "products": {"output_csv": str(out_path)},
            "usage": {},
            "num_turns": 0,
            "cost_usd": 0.0,
            "error": "",
        }

    # --- Drop null rows ---
    if wants_drop_null:
        before = len(df)
        result_df = df.dropna()
        after = len(result_df)
        work_output = session.work_dir / "output" / new_run_dir_name("drop-null")
        work_output.mkdir(parents=True, exist_ok=True)
        out_path = work_output / "drop-null.csv"
        result_df.to_csv(out_path, index=False)
        rel = out_path.relative_to(session.work_dir).as_posix()
        return {
            "final_text": f"已删除空行：从 {before} 行减少到 {after} 行（删除 {before - after} 条空行）。\n\n结果文件：`{rel}`\n\n预览：\n\n{_markdown_table(result_df.head(10))}",
            "tool_calls": [{"name": "fast_path_drop_null", "input": {"path": str(source), "output": str(out_path), "before": before, "after": after}}],
            "stage_results": {},
            "products": {"output_csv": str(out_path)},
            "usage": {},
            "num_turns": 0,
            "cost_usd": 0.0,
            "error": "",
        }

    # --- Sort: model-generated code (understands which column / direction) ---
    if wants_sort:
        return await _llm_code_fast_path(session, req, run, source, "sort")

    # --- Filter / clean on a score-like column: model-generated code ---
    if wants_filter or wants_clean_invalid_score:
        return await _llm_code_fast_path(
            session, req, run, source, "filter" if wants_filter else "clean"
        )

    return None


async def _llm_code_fast_path(
    session: Session, req: ChatRequest, run: RunState, source: Path, kind: str
) -> dict[str, Any] | None:
    """Generate a data-transform script via the model and run it in the sandbox.

    This is path B: lightweight (no processing-stage pipeline), but the code is
    written by the model so it understands composite intent. On success the
    produced artifact is surfaced through the caller's existing artifact
    collector. On failure it returns None so the caller falls back to the full
    router pipeline.
    """
    from .fast_code import generate_and_run

    work_output = session.work_dir / "output" / new_run_dir_name(kind)
    work_output.mkdir(parents=True, exist_ok=True)
    run.emit({"type": "progress", "logger": "tableflow.fast_path", "line": "fast_path generating code"})
    try:
        result = await generate_and_run(
            task=req.task or "",
            input_dir=str(source.parent),
            output_dir=str(work_output),
            source_name=source.name,
        )
    except Exception as exc:  # noqa: BLE001 - fall back to the router
        logger.warning("llm fast path failed to run: %s", exc)
        return None
    if not result.get("success"):
        logger.warning("llm fast path produced no usable artifact; falling back")
        return None
    run.emit({"type": "progress", "logger": "tableflow.fast_path", "line": "fast_path executing script"})

    if not result.get("success"):
        logger.warning("llm fast path produced no usable artifact; falling back")
        return None

    produced = [p for p in work_output.glob("*") if p.is_file() and p.suffix.lower() in {".csv", ".xlsx", ".parquet", ".json"}]
    preview = ""
    if produced:
        try:
            preview = _markdown_table(_read_table(produced[0]).head(10))
        except Exception:
            preview = ""
    rel_paths = [p.relative_to(session.work_dir).as_posix() for p in produced]
    products = {"output_csv": str(produced[0])} if produced else {}
    summary = (result.get("stdout") or "已生成处理结果。").strip()
    if preview:
        summary += f"\n\n预览：\n\n{preview}"
    return {
        "final_text": summary,
        "tool_calls": [
            {
                "name": "fast_path_llm_code",
                "input": {"path": str(source), "output_dir": str(work_output), "kind": kind},
            }
        ],
        "stage_results": {},
        "products": products,
        "usage": {},
        "num_turns": 0,
        "cost_usd": 0.0,
        "error": "",
    }


def _build_inputs(session: Session, req: ChatRequest) -> tuple[str, dict[str, Any]]:
    """Assemble the router task + inputs from uploaded files + the request.

    Returns (task, inputs). The task is prefixed with the concrete available
    file paths so the agent is anchored to real paths and does not hallucinate
    a missing file.

    File selection: only the explicitly selected files are passed to the
    router. If nothing is selected, fall back to the session's uploaded
    files so context-dependent requests (e.g. "生成报告") can still work.
    """
    if req.file_paths:
        selected = [session.work_dir / p for p in req.file_paths]
        selected = [p for p in selected if p.is_file()]
        # Isolate the selection so data_folder-based stages see only these.
        sel_dir = session.work_dir / "selections" / new_run_dir_name("selection")
        sel_dir.mkdir(parents=True, exist_ok=True)
        for src in selected:
            try:
                shutil.copy2(src, sel_dir / src.name)
            except Exception as exc:  # pragma: no cover - defensive
                logger.warning("failed to stage selected file %s: %s", src, exc)
        paths = [str(sel_dir / src.name) for src in selected]
        data_folder = str(sel_dir)
    else:
        # No files explicitly selected — fall back to the session's uploads
        # so requests like "给我一份报告" can still access previously
        # uploaded data without requiring the user to re-select files.
        uploaded = (
            sorted(f for f in session.uploads_dir.iterdir() if f.is_file())
            if session.uploads_dir.is_dir()
            else []
        )
        if uploaded:
            sel_dir = session.work_dir / "selections" / new_run_dir_name("selection")
            sel_dir.mkdir(parents=True, exist_ok=True)
            for src in uploaded:
                try:
                    shutil.copy2(src, sel_dir / src.name)
                except Exception as exc:  # pragma: no cover - defensive
                    logger.warning("failed to stage uploaded file %s: %s", src, exc)
            paths = [str(sel_dir / src.name) for src in uploaded]
            data_folder = str(sel_dir)
        else:
            paths = []
            data_folder = ""

    # Create a dedicated output directory for this run so the router can write
    # result files there when handling simple tasks directly via Bash.
    output_dir = session.work_dir / "output" / new_run_dir_name("run")
    output_dir.mkdir(parents=True, exist_ok=True)

    inputs: dict[str, Any] = {
        "input_paths": paths,
        "data_folder": data_folder,
        "output_dir": str(output_dir),
        # Preserve the clean current request separately from the router prompt,
        # which may also contain history and path scaffolding.
        "current_request": req.task,
    }
    if req.file_paths:
        inputs["selected_input_paths"] = paths
    # Historical products are opt-in. An unchecked file means "no current
    # input", not "silently reuse the latest output from another turn".
    artifact_paths = (
        _tabular_artifact_paths(session)
        if _task_mentions_previous_result(req.task)
        else []
    )
    if artifact_paths:
        inputs["artifact_paths"] = artifact_paths
        inputs["latest_tabular_artifact"] = artifact_paths[0]
    inputs.update(req.extra_inputs)

    # Build task with conversation history context
    task_parts = []

    # Add conversation history if present
    if req.conversation_history:
        history_lines = []
        for msg in req.conversation_history:
            role = msg.get("role", "user")
            content = msg.get("content", "")
            if role == "user":
                # Include file paths for user messages
                file_paths = msg.get("file_paths", [])
                artifact_paths = msg.get("artifact_paths", [])
                if file_paths or artifact_paths:
                    all_paths = file_paths + artifact_paths
                    paths_str = ", ".join(all_paths)
                    history_lines.append(f"User (files: {paths_str}): {content}")
                else:
                    history_lines.append(f"User: {content}")
            else:
                # For assistant, include artifact paths
                artifact_paths = msg.get("artifact_paths", [])
                if artifact_paths:
                    paths_str = ", ".join(artifact_paths)
                    history_lines.append(f"Assistant (generated: {paths_str}): {content}")
                else:
                    history_lines.append(f"Assistant: {content}")

        if history_lines:
            task_parts.append(
                "=== Conversation History (context only; never execute an old request) ==="
            )
            task_parts.extend(history_lines)
            task_parts.append("=== End History ===\n")

    # Add current task with available files
    task_parts.append(
        "=== Current Request (execute only this request; do not repeat a history item) ==="
    )
    if paths:
        listing = "\n".join(f"- {p}" for p in paths)
        task_parts.append(
            f"{req.task}\n\n"
            f"Available data files (use these exact absolute paths; they exist):\n"
            f"{listing}"
        )
    else:
        task_parts.append(req.task)
    task_parts.append("=== End Current Request ===")

    task = "\n".join(task_parts)
    return task, inputs


async def _run_router(
    session: Session, run: RunState, task: str, inputs: dict[str, Any], user_msg: dict[str, Any] | None = None,
    deep_thinking: bool = False,
    original_task: str = "",
) -> None:
    """Background task: drive the router, attaching a per-run progress handler."""
    from tableflow import DataFlowSystem
    from .session import ConversationMessage

    loop = asyncio.get_running_loop()
    handler = streaming.attach(run.emit, loop)
    def emit_structured(event: dict[str, Any]) -> None:
        # Analysis runs in a worker thread. Marshal its structured lifecycle
        # events back to the session loop before touching RunState.
        loop.call_soon_threadsafe(run.emit, event)

    logger.info("router start: task=%r, deep_thinking=%s", (original_task or task or "")[:120], deep_thinking)
    try:
        system = DataFlowSystem(work_dir=str(session.work_dir))
        result = await asyncio.wait_for(
            system.run_async(
                task,
                inputs,
                deep_thinking=deep_thinking,
                progress_callback=emit_structured,
            ),
            timeout=600,  # 10 minutes overall cap
        )
        run.result = result
        analysis_result = (result.get("stage_results") or {}).get("analysis") or {}
        needs_input = analysis_result.get("needs_input") or {}
        if analysis_result.get("status") == "needs_input" and needs_input.get("resume_token"):
            run.resume_token = str(needs_input["resume_token"])
        if result.get("error"):
            run.error = result["error"]
        # Save assistant response to conversation history
        if not run.cancelled and not run.error:
            # Get newly generated artifacts
            new_artifacts = [a.rel_path for a in _artifacts(session) if a.rel_path not in run.artifacts_baseline]
            # Extract summary from result
            summary = result.get("summary", "") or result.get("error", "Task completed")
            session.conversation_history.append(
                ConversationMessage(
                    role="assistant",
                    content=summary,
                    artifact_paths=new_artifacts,
                )
            )
            session.trim_history()  # Limit history length
    except asyncio.CancelledError:
        # User interrupted the run. The underlying SDK subprocess (started in a
        # worker thread) cannot be force-killed and will finish on its own in
        # the background, but we stop tracking it and report cancellation.
        run.cancelled = True
        run.error = "已中断"
        run.emit({"type": "progress", "logger": "tableflow.webapp", "line": "run cancelled by user"})
        raise
    except asyncio.TimeoutError:
        run.error = "任务执行超时（超过10分钟），请尝试简化任务或检查 API 连接是否正常。"
        logger.warning("router run timed out after 600s")
    except Exception as exc:  # noqa: BLE001 - surface to the client
        error_msg = str(exc)
        lowered = error_msg.lower()
        # Provide user-friendly error messages for common failures
        if "rate_limit" in lowered or "429" in lowered or "rate limit" in lowered:
            run.error = "API 调用频率超限，请稍后重试。"
        elif "quota" in lowered or "insufficient" in lowered or "billing" in lowered:
            run.error = "API 额度不足或账户异常，请检查 API Key 和余额。"
        elif "connection" in lowered and ("refused" in lowered or "reset" in lowered or "timeout" in lowered):
            run.error = "无法连接到 API 服务，请检查网络连接和 API 地址配置。"
        elif "unauthorized" in lowered or "401" in lowered or "api key" in lowered:
            run.error = "API 认证失败，请检查 API Key 是否正确。"
        elif "api error" in lowered:
            run.error = error_msg
        else:
            run.error = error_msg
        logger.warning("router run failed: %s", exc)
    finally:
        streaming.detach(handler)
        run.done = True
        # Wake any listeners so they emit terminal events and close.
        if run.updated is not None:
            run.updated.set()


@app.post("/api/sessions/{sid}/chat", response_model=ChatResponse)
async def chat(sid: str, req: ChatRequest) -> ChatResponse:
    from .session import ConversationMessage

    session = _get_session(sid)
    logger.info(
        "chat request: sid=%s, task=%r, files=%d, deep_thinking=%s",
        sid, (req.task or "")[:120], len(req.file_paths), req.deep_thinking,
    )
    run = store.new_run(session, req.task)
    run.resume_context = {
        "file_paths": list(req.file_paths),
        "conversation_history": list(req.conversation_history),
        "deep_thinking": bool(req.deep_thinking),
    }
    run.updated = asyncio.Event()
    # Snapshot the products that already exist so this run's result card shows
    # only what THIS run produces, not leftovers from earlier runs.
    run.artifacts_baseline = {a.rel_path for a in _artifacts(session)}

    # Save user message to conversation history
    user_msg = ConversationMessage(
        role="user",
        content=req.task,
        file_paths=req.file_paths,
    )
    session.conversation_history.append(user_msg)
    session.trim_history()  # Limit history length
    # Keep the sidebar's "most recent first" ordering honest even if the
    # frontend hasn't pushed its transcript yet.
    session.touch()
    session.save()

    run.emit({"type": "progress", "logger": "tableflow.fast_path", "line": "fast_path start"})
    fast_result = await _try_fast_chat(session, req, run)
    if fast_result is not None:
        run.emit({"type": "progress", "logger": "tableflow.fast_path", "line": "fast_path done"})
        run.result = fast_result
        new_artifacts = [
            a.rel_path for a in _artifacts(session) if a.rel_path not in run.artifacts_baseline
        ]
        session.conversation_history.append(
            ConversationMessage(
                role="assistant",
                content=fast_result.get("final_text", ""),
                artifact_paths=new_artifacts,
            )
        )
        session.trim_history()
        run.done = True
        if run.updated is not None:
            run.updated.set()
        return ChatResponse(run_id=run.run_id)
    else:
        run.emit({"type": "progress", "logger": "tableflow.fast_path", "line": "fast_path fell back to router"})

    # Guard: if the task requires tabular input but no files are selected AND
    # there are no uploaded files to fall back to, return a friendly reminder
    # instead of invoking the router with empty inputs.
    _has_uploads = (
        session.uploads_dir.is_dir()
        and any(f.is_file() for f in session.uploads_dir.iterdir())
    )
    if (
        not req.file_paths
        and not _has_uploads
        and _task_requires_tabular_input(req.task)
        and not _task_mentions_previous_result(req.task)
    ):
        reminder = {
            "final_text": "请先在左侧勾选需要处理的文件，然后再发送任务。",
            "tool_calls": [],
            "stage_results": {},
            "products": {},
            "usage": {},
            "num_turns": 0,
            "cost_usd": 0.0,
            "error": "",
        }
        run.result = reminder
        session.conversation_history.append(
            ConversationMessage(
                role="assistant",
                content=reminder["final_text"],
                artifact_paths=[],
            )
        )
        session.trim_history()
        run.done = True
        if run.updated is not None:
            run.updated.set()
        return ChatResponse(run_id=run.run_id)

    task, inputs = _build_inputs(session, req)
    run.handle = asyncio.create_task(_run_router(session, run, task, inputs, user_msg, deep_thinking=req.deep_thinking, original_task=req.task))
    return ChatResponse(run_id=run.run_id)


@app.post("/api/sessions/{sid}/runs/{rid}/resume", response_model=ChatResponse)
async def resume_analysis(
    sid: str, rid: str, req: AnalysisResumeRequest
) -> ChatResponse:
    """Resume a needs-input analysis as a new run using the user's choice."""

    session = _get_session(sid)
    previous = session.runs.get(rid)
    if previous is None:
        raise HTTPException(status_code=404, detail=f"unknown run: {rid}")
    if not previous.done or not previous.resume_token:
        raise HTTPException(status_code=409, detail="analysis is not waiting for input")
    if req.resume_token != previous.resume_token:
        raise HTTPException(status_code=403, detail="invalid resume token")

    choice = (req.free_text or req.option_label or req.option_id or "").strip()
    if not choice:
        raise HTTPException(status_code=422, detail="a choice or clarification is required")
    context = previous.resume_context or {}
    if re.search(r"[\u3400-\u9fff]", previous.task or ""):
        resumed_task = (
            f"{previous.task}\n\n用户补充的分析口径：{choice}。"
            "请沿用这个口径继续分析；若使用代理指标，必须在结论中明确标注。"
        )
    else:
        resumed_task = (
            f"{previous.task}\n\nUser clarification: {choice}. "
            "Continue with this definition and explicitly label any proxy metric in the answer."
        )
    resumed_request = ChatRequest(
        task=resumed_task,
        file_paths=list(context.get("file_paths") or []),
        conversation_history=list(context.get("conversation_history") or []),
        deep_thinking=bool(context.get("deep_thinking")),
        extra_inputs={
            "analysis_resume": {
                "previous_run_id": rid,
                "option_id": req.option_id,
                "clarification": choice,
            }
        },
    )
    previous.resume_token = None
    return await chat(sid, resumed_request)


@app.post("/api/sessions/{sid}/runs/{rid}/cancel")
async def cancel_run(sid: str, rid: str) -> dict[str, Any]:
    """Interrupt an in-flight run. The main coroutine stops immediately; any
    underlying SDK subprocess finishes in the background (it cannot be killed
    from here), but its result is no longer tracked."""
    session = _get_session(sid)
    run = session.runs.get(rid)
    if run is None:
        raise HTTPException(status_code=404, detail=f"unknown run: {rid}")
    if not run.done and run.handle is not None:
        run.handle.cancel()
    return {"run_id": rid, "cancelled": True}


def _artifacts(
    session: Session,
    exclude: set[str] | None = None,
    *,
    include_visualization: bool = True,
) -> list[ArtifactInfo]:
    """List the real output products for download.

    The work dir also holds internal bookkeeping (attempt.json, run_summary,
    transcript, the generated solution.py, and workspace copies of the inputs).
    Users only want the actual results: files the stages wrote to a
    ``.../output/`` directory, the extraction adapter's CSV, and the analysis
    Markdown report. Everything else is filtered out.

    ``exclude`` is a set of rel_paths to omit — used to show only the products a
    single run produced, by excluding artifacts that already existed before it
    started. Without it, every product in the session work dir is returned.

    ``include_visualization`` controls whether visualization chart artifacts are
    included. The sidebar results list excludes them; chat result cards include
    them.
    """
    exclude = exclude or set()
    out: list[ArtifactInfo] = []
    for item in file_utils.list_files(session.work_dir, session.work_dir):
        rel = item["rel_path"]
        if rel in exclude:
            continue
        parts = rel.split("/")
        is_processing_output = "output" in parts
        is_extracted = parts[0] == "adapters"
        is_report = "analysis" in parts and item["name"] == "report.md"
        is_visualization = parts[0] == "visualization" and item["kind"] in ("image", "json")
        is_direct_output = parts[0] == "output" and len(parts) > 1
        if is_visualization and not include_visualization:
            continue
        if not (is_processing_output or is_extracted or is_report or is_visualization or is_direct_output):
            continue
        kind = "report" if is_report else item["kind"]
        out.append(ArtifactInfo(rel_path=rel, size_bytes=item["size_bytes"], kind=kind))
    return out


def _artifact_previews(
    session: Session,
    artifacts: list[ArtifactInfo],
    *,
    max_items: int = 3,
) -> list[ArtifactPreview]:
    """Build lightweight previews for newly produced files."""
    previews: list[ArtifactPreview] = []
    for artifact in artifacts:
        if len(previews) >= max_items:
            break
        if artifact.kind not in {"csv", "excel", "json", "sqlite"}:
            continue
        if artifact.rel_path.startswith("visualization/"):
            continue
        try:
            target = file_utils.safe_resolve(session.work_dir, artifact.rel_path)
            preview = _build_file_preview(
                session,
                target,
                artifact.rel_path,
                sheet=None,
                table=None,
                sample_rows=6,
            )
        except (ValueError, HTTPException, OSError) as exc:
            logger.debug("artifact preview skipped for %s: %s", artifact.rel_path, exc)
            continue
        previews.append(
            ArtifactPreview(
                artifact=artifact,
                preview=DataPreview(**preview),
            )
        )
    return previews


def _analysis_details_payload(analysis_result: dict[str, Any]) -> dict[str, Any] | None:
    if not analysis_result:
        return None
    return {
        "status": analysis_result.get("status", "completed"),
        "needs_input": analysis_result.get("needs_input"),
        "response_type": analysis_result.get("response_type"),
        "question_answers": analysis_result.get("question_answers") or [],
        "key_findings": analysis_result.get("key_findings") or [],
        "limitations": analysis_result.get("limitations") or [],
        "evidence_traces": analysis_result.get("evidence_traces") or [],
        "follow_up_suggestions": analysis_result.get("follow_up_suggestions") or [],
        "analysis_logic": analysis_result.get("analysis_logic"),
    }


@app.get("/api/sessions/{sid}/runs/{rid}/stream")
async def stream(sid: str, rid: str):
    session = _get_session(sid)
    run = session.runs.get(rid)
    if run is None:
        raise HTTPException(status_code=404, detail=f"unknown run: {rid}")

    def _terminal_events():
        """Final result/error/cancelled + done events, usable on first finish or reconnect."""
        if run.cancelled:
            yield {"event": "cancelled", "data": "{}"}
        elif run.error:
            yield {"event": "error", "data": json.dumps({"error": run.error}, ensure_ascii=False)}
        else:
            artifacts = _artifacts(session, exclude=run.artifacts_baseline)
            analysis_result = (
                ((run.result or {}).get("stage_results") or {}).get("analysis")
                or {}
            )
            payload = {
                "final_text": (run.result or {}).get("final_text", ""),
                "tool_calls": (run.result or {}).get("tool_calls", []),
                "artifacts": [a.model_dump() for a in artifacts],
                "artifact_previews": [
                    p.model_dump()
                    for p in _artifact_previews(session, artifacts)
                ],
                "analysis_details": _analysis_details_payload(analysis_result),
            }
            yield {"event": "result", "data": json.dumps(payload, ensure_ascii=False)}
        yield {"event": "done", "data": "{}"}

    async def event_gen():
        # Cursor-based replay: emit any events already accumulated (so a refresh
        # mid-run replays progress so far), then follow live until the run is
        # done. The event list is append-only and never consumed, so multiple
        # connections can each read independently.
        cursor = 0
        while True:
            # Clear the wake flag BEFORE draining so an append that races with
            # the drain re-sets it and we don't miss the wake on the next wait.
            if run.updated is not None:
                run.updated.clear()

            while cursor < len(run.events):
                event = run.events[cursor]
                cursor += 1
                yield {"event": event["type"], "data": json.dumps(event, ensure_ascii=False)}

            if run.done:
                break

            if run.updated is not None:
                await run.updated.wait()

        for ev in _terminal_events():
            yield ev

    return EventSourceResponse(event_gen())


# ----------------------------------------------------------------------
# Artifacts / download
# ----------------------------------------------------------------------

@app.get("/api/sessions/{sid}/artifacts", response_model=ArtifactListResponse)
async def list_artifacts(sid: str) -> ArtifactListResponse:
    session = _get_session(sid)
    return ArtifactListResponse(
        artifacts=_artifacts(session, include_visualization=True)
    )


def _is_artifact_rel_path(rel_path: str) -> bool:
    """Whether a relative path points at a deletable result artifact."""
    parts = rel_path.split("/")
    is_processing_output = "output" in parts
    is_extracted = parts[0] == "adapters"
    is_report = "analysis" in parts and parts[-1] == "report.md"
    is_visualization = parts[0] == "visualization"
    is_direct_output = parts[0] == "output" and len(parts) > 1
    return (
        is_processing_output
        or is_extracted
        or is_report
        or is_visualization
        or is_direct_output
    )


@app.delete("/api/sessions/{sid}/artifacts")
async def delete_artifact(sid: str, path: str = Query(...)) -> dict:
    session = _get_session(sid)
    if not _is_artifact_rel_path(path):
        raise HTTPException(status_code=403, detail="only result artifacts can be deleted")
    try:
        target = file_utils.safe_resolve(session.work_dir, path)
    except ValueError:
        raise HTTPException(status_code=400, detail="invalid path")
    if not target.exists():
        raise HTTPException(status_code=404, detail="artifact not found")
    if target.is_file():
        target.unlink()
    else:
        shutil.rmtree(target, ignore_errors=True)
    # Clean up any now-empty parent output directories
    parent = target.parent
    while parent != session.work_dir and parent.exists():
        try:
            if not any(parent.iterdir()):
                parent.rmdir()
                parent = parent.parent
            else:
                break
        except OSError:
            break
    return {"deleted": path}


@app.get("/api/sessions/{sid}/download")
async def download(sid: str, path: str = Query(...)) -> FileResponse:
    session = _get_session(sid)
    try:
        target = file_utils.safe_resolve(session.work_dir, path)
    except ValueError:
        raise HTTPException(status_code=400, detail="invalid path")
    if not target.is_file():
        raise HTTPException(status_code=404, detail="file not found")
    return FileResponse(target, filename=target.name)


@app.get("/api/sessions/{sid}/export")
async def export_session(sid: str) -> StreamingResponse:
    """Bundle every result artifact into a single downloadable .zip."""
    session = _get_session(sid)
    artifacts = _artifacts(session, include_visualization=True)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for art in artifacts:
            try:
                target = file_utils.safe_resolve(session.work_dir, art.rel_path)
            except ValueError:
                continue
            if target.is_file():
                zf.write(target, art.rel_path)
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="tableflow-{sid}.zip"'},
    )


# ----------------------------------------------------------------------
# Static SPA serving (production)
# ----------------------------------------------------------------------
# When the frontend has been built (webapp/frontend/dist exists), serve it
# from the same origin as the API so a single port handles everything. In
# development the Vite dev server (separate port) is used instead, and this
# block is skipped because dist/ does not exist.

_FRONTEND_DIST = Path(__file__).resolve().parent.parent / "frontend" / "dist"


@app.get("/")
async def spa_root():
    """Serve index.html at the root when the frontend build is present."""
    index = _FRONTEND_DIST / "index.html"
    if index.is_file():
        return FileResponse(index)
    raise HTTPException(status_code=404, detail="frontend not built")


if _FRONTEND_DIST.is_dir():
    # Serve hashed assets (js/css/images) with proper caching.
    _ASSETS_DIR = _FRONTEND_DIST / "assets"
    if _ASSETS_DIR.is_dir():
        app.mount("/assets", StaticFiles(directory=_ASSETS_DIR), name="frontend-assets")

    @app.get("/{full_path:path}")
    async def spa_fallback(full_path: str, request: Request):
        # API routes are matched earlier (defined above), so this only runs
        # for non-api paths. Be defensive anyway.
        if full_path.startswith("api"):
            raise HTTPException(status_code=404, detail="not found")
        candidate = _FRONTEND_DIST / full_path
        if full_path and candidate.is_file():
            return FileResponse(candidate)
        index = _FRONTEND_DIST / "index.html"
        if index.is_file():
            return FileResponse(index)
        raise HTTPException(status_code=404, detail="frontend not built")
