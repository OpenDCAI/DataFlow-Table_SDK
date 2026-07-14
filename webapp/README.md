# TableFlow Chat — Web UI

A chat-style web frontend for the TableFlow SDK. Upload data files, describe a
task in natural language, watch the router run extraction / processing /
analysis stages in real time, and download the results.

- **Backend** — FastAPI, a thin consumer of the `tableflow` SDK. It calls the
  public `DataFlowSystem.run_async` entry point and streams progress over SSE,
  derived from the SDK's existing `tableflow` logger (no SDK code is modified).
- **Frontend** — React + Vite + TypeScript SPA.

> ⚠️ **Local single-user tool.** There is no authentication. Do not expose this
> server to the public internet. CORS is restricted to localhost dev origins.

## Architecture

```
Browser (React SPA, :5173)
   │  REST: create session, upload, chat, download
   │  SSE:  /runs/{id}/stream  ← live progress
   ▼
FastAPI (webapp/backend, :8001)
   │  DataFlowSystem.run_async(task, inputs)
   │  QueueLogHandler attached to the "tableflow" logger → asyncio.Queue → SSE
   ▼
tableflow SDK  (extraction → processing → analysis, router-driven)
```

Per session, files live under `tableflow_runs/webapp/<session_id>/`:
`uploads/` for inputs, stage output folders for products.

## Prerequisites

- The `tableflow` SDK installed and credentials configured through
  `DF_API_KEY` / `DF_API_URL` or a repo-root `config.local.py`. See the project
  root README.
- Python deps: `pip install -e ".[web]"` (adds fastapi, uvicorn,
  python-multipart, sse-starlette).
- Node.js 18+ for the frontend.

## Run

**Backend** (from the repo root):

```bash
uvicorn webapp.backend.main:app --host 0.0.0.0 --reload --reload-dir webapp/backend --port 8001
```

For long-running table tasks where you are not editing backend code, omit
`--reload` for the most stable run:

```bash
uvicorn webapp.backend.main:app --host 0.0.0.0 --port 8001
```

**Frontend** (in a second terminal):

```bash
cd webapp/frontend
npm install      # first time only
npm run dev
```

Open http://localhost:5173. The Vite dev server proxies `/api` to the backend
on `:8001`.

## Production (optional)

Build the SPA and serve it however you like (the backend does not bundle it):

```bash
cd webapp/frontend && npm run build   # outputs dist/
```

## API summary

| Method | Path | Purpose |
| --- | --- | --- |
| POST | `/api/sessions` | create a session |
| POST | `/api/sessions/{sid}/files` | upload files (multipart) |
| GET | `/api/sessions/{sid}/files` | list uploaded files |
| POST | `/api/sessions/{sid}/chat` | start a router run → `run_id` |
| GET | `/api/sessions/{sid}/runs/{rid}/stream` | SSE: `progress` / `stage` / `result` / `error` / `done` |
| GET | `/api/sessions/{sid}/artifacts` | list downloadable products |
| GET | `/api/sessions/{sid}/download?path=` | download one product (path-traversal guarded) |
