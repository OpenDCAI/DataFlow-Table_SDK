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
import json
import logging
import shutil
import uuid
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from sse_starlette.sse import EventSourceResponse

from . import files as file_utils
from . import streaming
from .schemas import (
    ArtifactInfo,
    ArtifactListResponse,
    ChatRequest,
    ChatResponse,
    FileInfo,
    FileListResponse,
    SessionInfo,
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


@app.get("/api/sessions/{sid}", response_model=SessionInfo)
async def get_session_info(sid: str) -> SessionInfo:
    session = _get_session(sid)
    return SessionInfo(session_id=session.session_id, work_dir=str(session.work_dir))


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
                rel_path=str(dest.relative_to(session.work_dir)),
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
# Chat / runs
# ----------------------------------------------------------------------

def _build_inputs(session: Session, req: ChatRequest) -> tuple[str, dict[str, Any]]:
    """Assemble the router task + inputs from uploaded files + the request.

    Returns (task, inputs). The task is prefixed with the concrete available
    file paths so the agent is anchored to real paths and does not hallucinate
    a missing file.

    File selection: when the user explicitly selects files, we must ensure the
    analysis stage (which scans a whole ``data_folder``) only sees those files
    — otherwise it would analyze every upload regardless of the selection. So
    for an explicit selection we materialize an isolated input folder
    containing just the chosen files and point data_folder at it. With no
    selection, the full uploads dir is used.
    """
    if req.file_paths:
        selected = [session.work_dir / p for p in req.file_paths]
        selected = [p for p in selected if p.is_file()]
        # Isolate the selection so data_folder-based stages see only these.
        sel_dir = session.work_dir / "selections" / uuid.uuid4().hex[:8]
        sel_dir.mkdir(parents=True, exist_ok=True)
        for src in selected:
            try:
                shutil.copy2(src, sel_dir / src.name)
            except Exception as exc:  # pragma: no cover - defensive
                logger.warning("failed to stage selected file %s: %s", src, exc)
        paths = [str(sel_dir / src.name) for src in selected]
        data_folder = str(sel_dir)
    else:
        paths = [
            str(session.uploads_dir / f.name)
            for f in session.uploads_dir.iterdir()
            if f.is_file()
        ] if session.uploads_dir.exists() else []
        data_folder = str(session.uploads_dir)

    inputs: dict[str, Any] = {
        "input_paths": paths,
        "data_folder": data_folder,
    }
    inputs.update(req.extra_inputs)

    if paths:
        listing = "\n".join(f"- {p}" for p in paths)
        task = (
            f"{req.task}\n\n"
            f"Available data files (use these exact absolute paths; they exist):\n"
            f"{listing}"
        )
    else:
        task = req.task
    return task, inputs


async def _run_router(
    session: Session, run: RunState, task: str, inputs: dict[str, Any]
) -> None:
    """Background task: drive the router, attaching a per-run progress handler."""
    from tableflow import DataFlowSystem

    loop = asyncio.get_running_loop()
    handler = streaming.attach(run.emit, loop)
    try:
        system = DataFlowSystem(work_dir=str(session.work_dir))
        result = await system.run_async(task, inputs)
        run.result = result
        if result.get("error"):
            run.error = result["error"]
    except asyncio.CancelledError:
        # User interrupted the run. The underlying SDK subprocess (started in a
        # worker thread) cannot be force-killed and will finish on its own in
        # the background, but we stop tracking it and report cancellation.
        run.cancelled = True
        run.error = "已中断"
        run.emit({"type": "progress", "logger": "tableflow.webapp", "line": "run cancelled by user"})
        raise
    except Exception as exc:  # noqa: BLE001 - surface to the client
        run.error = str(exc)
        logger.warning("router run failed: %s", exc)
    finally:
        streaming.detach(handler)
        run.done = True
        # Wake any listeners so they emit terminal events and close.
        if run.updated is not None:
            run.updated.set()


@app.post("/api/sessions/{sid}/chat", response_model=ChatResponse)
async def chat(sid: str, req: ChatRequest) -> ChatResponse:
    session = _get_session(sid)
    run = store.new_run(session, req.task)
    run.updated = asyncio.Event()
    # Snapshot the products that already exist so this run's result card shows
    # only what THIS run produces, not leftovers from earlier runs.
    run.artifacts_baseline = {a.rel_path for a in _artifacts(session)}
    task, inputs = _build_inputs(session, req)
    run.handle = asyncio.create_task(_run_router(session, run, task, inputs))
    return ChatResponse(run_id=run.run_id)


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


def _artifacts(session: Session, exclude: set[str] | None = None) -> list[ArtifactInfo]:
    """List the real output products for download.

    The work dir also holds internal bookkeeping (attempt.json, run_summary,
    transcript, the generated solution.py, and workspace copies of the inputs).
    Users only want the actual results: files the stages wrote to a
    ``.../output/`` directory, the extraction adapter's CSV, and the analysis
    Markdown report. Everything else is filtered out.

    ``exclude`` is a set of rel_paths to omit — used to show only the products a
    single run produced, by excluding artifacts that already existed before it
    started. Without it, every product in the session work dir is returned.
    """
    exclude = exclude or set()
    out: list[ArtifactInfo] = []
    for item in file_utils.list_files(session.work_dir, session.work_dir):
        rel = item["rel_path"]
        if rel in exclude:
            continue
        parts = rel.split("/")
        is_processing_output = "output" in parts
        is_extracted = parts[0] == "adapters" or item["name"] in ("extracted.csv", "extracted.xlsx")
        is_report = "analysis" in parts and item["name"] == "report.md"
        if not (is_processing_output or is_extracted or is_report):
            continue
        kind = "report" if is_report else item["kind"]
        out.append(ArtifactInfo(rel_path=rel, size_bytes=item["size_bytes"], kind=kind))
    return out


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
            payload = {
                "final_text": (run.result or {}).get("final_text", ""),
                "tool_calls": (run.result or {}).get("tool_calls", []),
                "artifacts": [
                    a.model_dump()
                    for a in _artifacts(session, exclude=run.artifacts_baseline)
                ],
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
    return ArtifactListResponse(artifacts=_artifacts(session))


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
