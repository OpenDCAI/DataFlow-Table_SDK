"""Stage runners that wrap each module's public Entry.

Each runner is async so it can be awaited from the router agent's async tools
and run concurrently in run_batch. The underlying module Entries are synchronous
(they call asyncio.run internally), so they run via asyncio.to_thread —
this gives each Entry its own event loop in a worker thread, avoiding the
"event loop already running" clash with the router agent's loop, while reusing
each module's full pipeline (sub-agents, hygiene, finalizers) unchanged.

The deterministic support helpers (input normalization, artifact-registry
adapters, output adapters, source counting) live in stage_support.py; the
runners import what they need from there.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

import pandas as pd

from .registry import StageSpec
from tableflow.core.config import get_model
from tableflow.core.file_types import IMAGE_SUFFIXES, SQLITE_SUFFIXES, TABULAR_SUFFIXES
from tableflow.core.naming import new_run_dir_name
from .stage_support import _source_row_count

logger = logging.getLogger(__name__)


def _stage_emitter(
    context: dict[str, Any], stage: str
) -> Callable[..., None]:
    """Structured lifecycle events for one stage invocation (web UI timeline).

    The analysis stage already streams rich ``analysis_event`` records through
    ``context["progress_callback"]``; extraction/processing/visualization only
    emitted log lines the frontend had to regex-translate. This emitter gives
    those stages the same structured channel: each call produces a
    ``stage_event`` dict sharing the analysis_event field shape (analysis_id/
    seq/phase/status/title/detail/elapsed_ms) plus ``stage`` and ``ts``.

    When no progress_callback is present (CLI/SDK use), every emit is a no-op,
    so stages behave exactly as before outside the web app. The callback must
    never break a run: failures are swallowed and logged at DEBUG.

    Localization: ``title``/``detail`` stay Chinese (the historical wire
    format, and the fallback for any client that does not translate), while
    callers additionally pass a stable ``message_key`` — and, where the text
    carries data, a ``detail_key`` plus ``detail_params``. The web UI looks
    those keys up in its own catalog so the timeline follows the user's
    language choice; unknown keys fall back to the literal title/detail.
    """
    callback = context.get("progress_callback")
    group_id = f"stage-{stage}-{uuid.uuid4().hex[:8]}"
    started = time.time()
    state = {"seq": 0}

    def emit(
        phase: str,
        status: str,
        title: str,
        detail: str | None = None,
        **extra: Any,
    ) -> None:
        if not callable(callback):
            return
        state["seq"] += 1
        event: dict[str, Any] = {
            "type": "stage_event",
            "analysis_id": group_id,
            "stage": stage,
            "seq": state["seq"],
            "phase": phase,
            "status": status,
            "title": title,
            "elapsed_ms": int((time.time() - started) * 1000),
            "ts": int(time.time() * 1000),
            "visibility": "user",
        }
        if detail:
            event["detail"] = str(detail)[:500]
        for key, value in extra.items():
            if value is not None:
                event[key] = value
        try:
            callback(dict(event))
        except Exception:  # pragma: no cover - UI channel must never break a run
            logger.debug("stage progress callback failed", exc_info=True)

    return emit


def _noop_emit(*args: Any, **kwargs: Any) -> None:
    """Default stage emitter: used when a runner impl is called directly."""


# Display payload caps for code/stdout riding on live SSE events. Generous
# enough for a real transform script, small enough that a runaway dump cannot
# flood the event stream (the full record stays in tool_events.jsonl).
_MAX_CODE_CHARS = 20000
_MAX_OUTPUT_CHARS = 8000

# Workspace tool → user-facing step title for the processing timeline.
# table_help is deliberately absent (pure documentation lookups are noise).
_PROCESSING_TOOL_TITLES = {
    "run_python": "正在运行 Python 处理数据…",
    "shell": "正在执行命令…",
    "view_xlsx": "正在查看工作簿…",
    "table_native": "正在操作工作簿…",
    "table_observe": "正在检查表格数据…",
    "submit": "正在提交处理结果…",
}


def _processing_tool_listener(
    emit: Callable[..., None]
) -> Callable[..., None]:
    """Bridge the processing workspace's per-tool dispatch records to the
    stage event channel (plan §3.7 layer 2: execution-event bridging).

    WorkspaceOwner.record() calls this for every dispatched tool with the
    tool name, duration, the tool's result, and the arguments it was called
    with. Only user-meaningful tools are forwarded; failures carry the
    result's error code in the detail.

    For run_python the generated source and its stdout ride along on the same
    event (``code``/``code_language``/``output``) so the web workbench can
    render what the agent wrote without a second event channel. Both are
    truncated: this is a display payload on a live SSE stream, not a log.
    """

    def listener(
        tool: str,
        seconds: float,
        result: Any,
        arguments: Any = None,
    ) -> None:
        title = _PROCESSING_TOOL_TITLES.get(str(tool))
        if not title:
            return
        detail = f"{tool} · {seconds:.1f}s"
        if isinstance(result, dict):
            err = result.get("error")
            if isinstance(err, dict) and err.get("code"):
                detail += f" · {err['code']}"
        extra: dict[str, Any] = {}
        if str(tool) == "run_python" and isinstance(arguments, dict):
            source = arguments.get("code")
            if isinstance(source, str) and source.strip():
                extra["code"] = source[:_MAX_CODE_CHARS]
                extra["code_language"] = "python"
            elif arguments.get("script"):
                # A saved script was re-run; name it rather than inlining it.
                extra["code_ref"] = str(arguments["script"])[:200]
            execution = result.get("execution") if isinstance(result, dict) else None
            if isinstance(execution, dict):
                out = execution.get("stdout") or ""
                err_out = execution.get("stderr") or ""
                combined = (str(out) + ("\n" + str(err_out) if err_out else "")).strip()
                if combined:
                    extra["output"] = combined[:_MAX_OUTPUT_CHARS]
                if execution.get("ok") is False:
                    extra["output_failed"] = True
        emit(
            "progress", "running", title,
            detail=detail,
            message_key=f"event.tool.{tool}",
            **extra,
        )

    return listener

def _specs_from_paths(paths: list[str]) -> list[dict[str, Any]]:
    """Build extraction datasource_specs from raw file paths.

    The webapp router only knows file paths (input_paths/data_folder), not the
    structured datasource_specs the extraction SDK expects. Infer the spec from
    each file's extension so extraction works from a bare path list — including
    images (type=image), which the SDK extracts tables from via vision.
    """
    specs: list[dict[str, Any]] = []
    for raw in paths:
        p = Path(raw)
        suffix = p.suffix.lower()
        name = p.stem or p.name
        if suffix in IMAGE_SUFFIXES:
            specs.append({
                "name": name,
                "type": "image",
                "connection_config": {"file_path": str(p.resolve())},
            })
        elif suffix in SQLITE_SUFFIXES:
            specs.append({
                "name": name,
                "type": "sqlite",
                "connection_config": {"database_path": str(p.resolve())},
            })
        elif suffix == ".parquet":
            specs.append({
                "name": name,
                "type": "parquet",
                "connection_config": {"file_path": str(p.resolve()), "table_name": name},
            })
        elif suffix in {".csv", ".tsv"}:
            specs.append({
                "name": name,
                "type": "csv",
                "connection_config": {"file_path": str(p.resolve()), "table_name": name},
            })
        # silently skip unknown types (e.g. .txt) — not SQL/image queryable
    return specs


def _collect_document_context(paths: list[str], *, max_chars: int = 12000) -> str:
    """Read small text documents (knowledge.md, *.txt, *.md) near the data.

    Unit definitions and domain notes in these files are critical for correct
    SQL/aggregation, but the datasource layer silently skips non-tabular files
    — so the semantic context dies at the handoff. Collect it here and hand it
    to extraction so the SQL generator sees the same knowledge the router does.
    """
    chunks: list[str] = []
    remaining = max_chars
    for raw in paths:
        if remaining <= 0:
            break
        p = Path(raw)
        if p.suffix.lower() not in {".md", ".txt", ".markdown"} or not p.is_file():
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        if not text:
            continue
        if len(text) > remaining:
            text = text[:remaining]
        chunks.append(f"[{p.name}]\n{text}")
        remaining -= len(text)
    return "\n\n".join(chunks)


# Datasource types the extraction SDK can query directly. Mirrors the spec
# shapes _specs_from_paths produces; _normalize_datasource_specs repairs any
# router-supplied spec whose type is not in this set.
_EXTRACTION_DATASOURCE_TYPES = {"csv", "sqlite", "parquet", "image"}


# File types extraction cannot query. Surfacing them explicitly (instead of
# silently dropping) lets run_extraction_stage fail fast and tell the router
# to use a different path (Bash / vision) — the silent skip made SQL guess
# table names in the WRONG datasources (measured: task_215/102).
_UNSUPPORTED_EXTRACTION_EXTS = {
    ".pdf", ".doc", ".docx", ".xls", ".xlsx",
    ".mp4", ".mov", ".avi", ".mkv", ".webm",
    ".ppt", ".pptx", ".zip", ".rar", ".7z",
}


def _unsupported_input_kinds(paths: list[str]) -> list[str]:
    """Return readable labels of input files extraction cannot handle."""
    kinds: list[str] = []
    for raw in paths:
        p = Path(raw)
        if not p.is_file():
            continue
        if p.suffix.lower() in _UNSUPPORTED_EXTRACTION_EXTS:
            label = f"{p.name} ({p.suffix.lower()})"
            if label not in kinds:
                kinds.append(label)
    return kinds


def _candidate_extraction_paths(inputs: dict[str, Any], context: dict[str, Any]) -> list[str]:
    global_inputs = context.get("global_inputs", {})
    raw: list[Any] = []
    for source in (inputs, global_inputs):
        for key in ("selected_input_paths", "input_paths", "artifact_paths"):
            raw.extend(source.get(key) or [])
    seen: set[str] = set()
    paths: list[str] = []
    for item in raw:
        text = str(item)
        if text and text not in seen:
            seen.add(text)
            paths.append(text)
    return paths


def _path_from_spec(spec: dict[str, Any], fallback_paths: list[str]) -> str | None:
    cfg = spec.get("connection_config") or {}
    explicit = (
        cfg.get("file_path")
        or cfg.get("path")
        or cfg.get("database_path")
        or spec.get("file_path")
        or spec.get("path")
        or spec.get("database_path")
    )
    if explicit:
        return str(explicit)

    name = str(spec.get("name") or spec.get("id") or "").strip()
    if not name:
        return None
    lowered = name.lower()
    for raw in fallback_paths:
        p = Path(raw)
        if p.name.lower() == lowered or p.stem.lower() == lowered:
            return str(p)
    return None


def _valid_datasource_spec(spec: dict[str, Any]) -> bool:
    ds_type = str(spec.get("type") or "").lower()
    if ds_type not in _EXTRACTION_DATASOURCE_TYPES:
        return False
    cfg = spec.get("connection_config") or {}
    if ds_type == "sqlite":
        return bool(cfg.get("database_path"))
    return bool(cfg.get("file_path"))


def _normalize_datasource_specs(
    raw_specs: Any,
    fallback_paths: list[str],
) -> list[dict[str, Any]]:
    """Repair router-supplied datasource_specs or infer them from file paths.

    The router is an LLM and may pass a truthy but malformed datasource_specs
    list, such as [{"name": "...", "type": ""}]. The extraction SDK expects a
    concrete type and connection_config, so normalize here instead of letting a
    bad spec fail and tempting the router to fall back to analysis.
    """
    normalized: list[dict[str, Any]] = []
    if isinstance(raw_specs, list):
        for item in raw_specs:
            if not isinstance(item, dict):
                continue
            spec = dict(item)
            cfg = dict(spec.get("connection_config") or {})
            spec["connection_config"] = cfg
            ds_type = str(spec.get("type") or "").lower()
            if ds_type in _EXTRACTION_DATASOURCE_TYPES and _valid_datasource_spec(spec):
                normalized.append(spec)
                continue

            path = _path_from_spec(spec, fallback_paths)
            if not path:
                continue
            inferred = _specs_from_paths([path])
            if not inferred:
                continue
            repaired = inferred[0]
            if spec.get("name"):
                repaired["name"] = str(spec["name"])
            normalized.append(repaired)

    if normalized:
        return normalized
    return _specs_from_paths(fallback_paths)


# ----------------------------------------------------------------------
# Inter-stage artifact registry
# ----------------------------------------------------------------------
# Stages publish their file products here; any downstream stage can consume
# them without a fixed pipeline order. The router composes stages freely
# (extraction→processing, processing→analysis, extraction→visualization, …)
# and the registry guarantees the handoff wiring: the newest tabular
# artifact wins, and each stage's explicit inputs always take precedence.


def _publish_artifact(context: dict[str, Any], stage: str, path: str, kind: str = "table") -> None:
    """Register a stage product (path-oriented adapter over the typed registry)."""
    from . import artifacts as _artifacts

    existing = [
        a for a in context.get("artifact_registry") or [] if a.path == str(path)
    ]
    if existing:
        return
    _artifacts.publish(context, stage=stage, kind=kind, path=path)
    context["latest_tabular_artifact"] = path


def _latest_artifact(context: dict[str, Any], *, kind: str = "table") -> str | None:
    """Newest registered artifact path of the given kind, or None."""
    from . import artifacts as _artifacts

    artifact = _artifacts.latest(context, kind=kind)
    return artifact.path if artifact else None


def _resolve_stage_inputs(
    inputs: dict[str, Any],
    context: dict[str, Any],
    *,
    legacy_keys: tuple[str, ...] = (),
) -> list[str]:
    """Resolve a downstream stage's input files from explicit args or registry.

    Precedence: explicit input_paths in the tool call → registered artifacts
    (newest first) → legacy context keys (extracted_csv / processed_folder).
    This is what lets the router compose stages in ANY order: a processing
    call without input_paths automatically receives whatever tabular files
    earlier stages produced, regardless of which stage produced them.
    """
    explicit = list(inputs.get("input_paths") or [])
    if explicit:
        return [str(p) for p in explicit]

    for key in legacy_keys:
        value = context.get(key)
        if value and Path(str(value)).is_file():
            return [str(value)]

    latest = _latest_artifact(context)
    if latest:
        return [latest]
    return []


# ----------------------------------------------------------------------
# Adapters between stages
# ----------------------------------------------------------------------

def extraction_result_to_csv(extraction_result: dict[str, Any], out_dir: Path) -> Path:
    """Serialize an extraction result to a downloadable file.

    For image-table extraction the result carries a neutral grid representation
    (``structured_table``) with merge spans — render that to .xlsx so a form's
    merged cells and nested headers are preserved. Otherwise fall back to a flat
    CSV from query_result_data. Returns the primary artifact path; for the xlsx
    case a CSV is also written alongside for convenience.
    """
    structured = extraction_result.get("structured_table")
    if structured and structured.get("cells"):
        from tableflow.core.table_repr import render_csv, render_xlsx

        # out_dir already carries a unique run name (see the caller), so the
        # files inside it just need a readable, content-describing name.
        out_dir.mkdir(parents=True, exist_ok=True)
        xlsx_path = render_xlsx(structured, out_dir / "extracted.xlsx")
        # also emit a flat CSV for downstream stages / quick preview
        csv_temporary = out_dir / "extracted.csv.tmp"
        try:
            render_csv(structured, csv_temporary)
            csv_temporary.replace(out_dir / "extracted.csv")
        except Exception as exc:  # pragma: no cover - convenience only
            logger.warning("extracted.csv (companion) render failed: %s", exc)
            try:
                csv_temporary.unlink(missing_ok=True)
            except OSError:
                pass  # Never advertise this temporary file as a CSV artifact.
        return xlsx_path

    data = extraction_result.get("query_result_data")
    if not data:
        raise ValueError("extraction result has no query_result_data to serialize")
    df = pd.DataFrame(data["data"], columns=data["columns"])
    out_dir.mkdir(parents=True, exist_ok=True)
    csv_path = out_dir / "extracted.csv"
    df.to_csv(csv_path, index=False)
    return csv_path


def processing_output_folder(processing_result: dict[str, Any]) -> Path:
    """Locate the explicitly delivered workspace output folder."""
    selected_output_dir = processing_result.get("selected_output_dir")
    if selected_output_dir:
        folder = Path(str(selected_output_dir))
        if folder.is_dir():
            return folder
        raise ValueError(f"processing selected output folder not found: {folder}")
    raise ValueError("processing result missing explicitly selected_output_dir")


def _first_tabular(paths: list[str]) -> str | None:
    for raw in paths:
        p = Path(raw)
        if p.is_file() and p.suffix.lower() in TABULAR_SUFFIXES:
            return str(p)
    return None


def _newest_tabular_in_folder(folder: str | Path | None) -> str | None:
    if not folder:
        return None
    base = Path(folder)
    if not base.exists():
        return None
    candidates = [
        p for p in base.rglob("*")
        if p.is_file() and p.suffix.lower() in TABULAR_SUFFIXES
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return str(candidates[0])


def _chart_type_from_text(text: str) -> str | None:
    lowered = (text or "").lower()
    mapping = [
        ("histogram", ("直方图", "分布图", "histogram", "hist")),
        ("scatter", ("散点图", "scatter")),
        ("line", ("折线图", "趋势图", "line")),
        ("bar", ("柱状图", "条形图", "bar", "column chart")),
    ]
    for chart_type, aliases in mapping:
        if any(alias in lowered for alias in aliases):
            return chart_type
    return None


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y", "on"}
    return bool(value)


def _visualization_source(inputs: dict[str, Any], context: dict[str, Any]) -> str:
    global_inputs = context.get("global_inputs", {})
    explicit = (
        inputs.get("path")
        or inputs.get("file_path")
        or inputs.get("input_path")
        or inputs.get("latest_tabular_artifact")
    )
    if explicit:
        return str(explicit)

    # Products generated earlier in the same routed run must win over older
    # session artifacts, especially for extraction→visualization chains.
    if context.get("extracted_csv"):
        return str(context["extracted_csv"])
    if context.get("extracted_artifact"):
        return str(context["extracted_artifact"])

    chosen = _newest_tabular_in_folder(context.get("processed_folder"))
    if chosen:
        return chosen

    for key in ("selected_input_paths", "input_paths", "artifact_paths"):
        chosen = _first_tabular(list(inputs.get(key) or []))
        if chosen:
            return chosen

    # If the Web UI staged an explicit file selection, prefer it before the
    # session-wide latest artifact.
    chosen = _first_tabular(list(global_inputs.get("selected_input_paths") or []))
    if chosen:
        return chosen

    if global_inputs.get("latest_tabular_artifact"):
        return str(global_inputs["latest_tabular_artifact"])

    for key in ("input_paths", "artifact_paths"):
        chosen = _first_tabular(list(global_inputs.get(key) or []))
        if chosen:
            return chosen

    processed = inputs.get("data_folder") or global_inputs.get("data_folder")
    chosen = _newest_tabular_in_folder(processed)
    if chosen:
        return chosen

    raise ValueError(
        "visualization stage needs a tabular path, input_paths, artifact_paths, "
        "latest_tabular_artifact, extracted_csv, or processed_folder"
    )


# ----------------------------------------------------------------------
# Stage runners
# ----------------------------------------------------------------------

async def run_extraction_stage(
    inputs: dict[str, Any], context: dict[str, Any]
) -> dict[str, Any]:
    """Extract and publish a table; optional SDK contracts are caller-declared.

    Thin lifecycle wrapper: emits structured start/complete/fail stage events
    for the web UI timeline around the real implementation. Kept as a wrapper
    (rather than threading emits through the body) because the implementation
    has several return paths that would each need a duplicate emit.
    """
    emit = _stage_emitter(context, "extraction")
    question = inputs.get("question") or inputs.get("task") or inputs.get("query") or ""
    emit(
        "start", "started", "正在提取数据…",
        detail=str(question)[:120] or None,
        message_key="event.extraction.start",
    )
    try:
        result = await _run_extraction_stage_impl(inputs, context)
    except Exception as exc:
        emit(
            "complete", "failed", "数据提取失败",
            detail=str(exc), message_key="event.extraction.failed",
        )
        raise
    ok = bool(result.get("success"))
    detail = None
    detail_key = None
    detail_params = None
    rows = result.get("query_result_data")
    if isinstance(rows, dict):
        rows = rows.get("data")
    if ok and isinstance(rows, list):
        detail = f"提取到 {len(rows)} 行数据"
        detail_key = "eventDetail.rows"
        detail_params = {"rows": len(rows)}
    elif not ok:
        detail = str(result.get("error") or "")[:300] or None
    # The generated SQL is the extraction stage's "source code": surface it on
    # the same event so the workbench can show what was actually run.
    sql = result.get("last_sql")
    code = str(sql)[:_MAX_CODE_CHARS] if isinstance(sql, str) and sql.strip() else None
    emit(
        "complete",
        "completed" if ok else "failed",
        "数据提取完成" if ok else "数据提取失败",
        detail=detail,
        message_key="event.extraction.done" if ok else "event.extraction.failed",
        detail_key=detail_key,
        detail_params=detail_params,
        code=code,
        code_language="sql" if code else None,
    )
    return result


async def _run_extraction_stage_impl(
    inputs: dict[str, Any], context: dict[str, Any]
) -> dict[str, Any]:
    """Extract and publish a table; optional SDK contracts are caller-declared."""
    from tableflow.extraction import ExtractionEntry

    # These legacy pointers must never identify a previous attempt as this output.
    context.pop("extracted_csv", None)
    context.pop("extracted_artifact", None)

    work_dir = Path(context.get("work_dir", "./dataflow_runs"))
    model = inputs.get("model_name", context.get("model_name", get_model()))

    question = inputs.get("question") or inputs.get("task") or inputs.get("query")
    if not question:
        raise ValueError("extraction stage needs a 'question' to query the datasources")
    # The router may supply bare paths or malformed datasource_specs. Normalize
    # both cases to the concrete schema expected by the extraction SDK.
    raw_paths = _candidate_extraction_paths(inputs, context)
    datasource_specs = _normalize_datasource_specs(
        inputs.get("datasource_specs"),
        raw_paths,
    )
    if not datasource_specs:
        unsupported = _unsupported_input_kinds(raw_paths)
        if unsupported:
            raise ValueError(
                "extraction cannot query these input types: "
                + ", ".join(unsupported)
                + ". Only CSV/Parquet/SQLite/image are SQL/image queryable. "
                "Use Bash (read the file directly) or another path instead."
            )
        raise ValueError("extraction stage needs 'datasource_specs' or usable 'input_paths'")

    # Hand off the ORIGINAL question plus any text documents' knowledge:
    # the extracted CSV alone loses unit/semantic context (measured failure
    # mode in benchmark runs), so downstream stages must see both.
    semantic_context = inputs.get("semantic_context") or _collect_document_context(raw_paths)
    original_question = str(
        context.get("task")
        or context.get("global_inputs", {}).get("current_request")
        or question
    )
    context["original_question"] = original_question
    # Publish the collected document knowledge so DOWNSTREAM stages inherit it:
    # processing reads context["semantic_context"] for its [Reference documents]
    # block — without this publish, extract→processing chains silently lose
    # every unit definition/domain note the router itself could see.
    if semantic_context:
        context["semantic_context"] = str(semantic_context)
    # The router paraphrases the question when calling the stage; the paraphrase
    # drops unit/format clauses (measured: handoff = lossy compression). Like
    # the processing stage, carry the verbatim question next to it.
    effective_question = question
    if original_question and original_question.strip() not in question:
        effective_question = (
            f"{question}\n\n[Original user question (verbatim)]\n{original_question}"
        )

    # semantic_context is deliberately NOT forwarded through optional_extract:
    # it is already passed explicitly below (inputs win inside the explicit
    # value), and forwarding it twice raises "got multiple values" (measured
    # in the live router run: every context-carrying call wasted one retry).
    optional_extract = {key: inputs[key] for key in (
        "output_contract", "output_contract_mode"
    ) if key in inputs}
    if "semantic_context" in inputs and not isinstance(inputs["semantic_context"], str):
        raise ValueError("extraction semantic_context must be a string")
    optional_entry = {}
    for key in ("repair_policy_mode", "repair_max_evidence_calls", "repair_max_submissions"):
        if key in inputs:
            optional_entry[key] = inputs[key]
    if "fast_model_name" in inputs:
        if not isinstance(inputs["fast_model_name"], str) or not inputs["fast_model_name"].strip():
            raise ValueError("extraction fast_model_name must be a nonempty string")
        optional_entry["fast_model_name"] = inputs["fast_model_name"]

    def _call() -> dict[str, Any]:
        entry = ExtractionEntry(model_name=model, base_savedir=str(work_dir / "extraction"), **optional_entry)
        return entry.extract(
            question=effective_question,
            datasource_specs=datasource_specs,
            required_columns=inputs.get("required_columns"),
            semantic_context=semantic_context,

            **optional_extract,
        )

    result = await asyncio.to_thread(_call)

    # Publish the extracted table as a CSV so downstream stages can consume it.
    if result.get("success") and result.get("query_result_data"):
        try:
            result["source_row_count"] = _source_row_count(datasource_specs)
        except Exception:  # counting must never break the stage
            pass
        try:
            csv_path = extraction_result_to_csv(
                result, work_dir / "adapters" / new_run_dir_name("extraction")
            )
            context["extracted_csv"] = str(csv_path)
            result["extracted_csv"] = str(csv_path)
            from . import artifacts as _artifacts

            artifact = _artifacts.publish(
                context,
                stage="extraction",
                kind="table",
                path=str(csv_path),
                provenance={
                    "datasource_specs": [
                        {k: v for k, v in spec.items() if k != "connection_config"}
                        | {"source": (spec.get("connection_config") or {}).get(
                            "database_path"
                        ) or (spec.get("connection_config") or {}).get("file_path"
                        )}
                        for spec in datasource_specs
                    ],
                    "sql": result.get("last_sql"),
                    "source_row_count": result.get("source_row_count"),
                },
                source_row_count=result.get("source_row_count"),
            )
            result["artifact"] = artifact.to_dict()
            # The stage summary surfaces the boundary verdict to the router;
            # duplicating coverage_warning here keeps that older signal path.
            if artifact.verification.status == "suspect":
                result["boundary_issues"] = list(artifact.verification.issues)
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("extraction→csv adapter failed: %s", exc)
    elif result.get("success"):
        # Empty extraction is a dead end, not a "zero rows" answer — measured
        # failure: router pointed extraction at video frames, got an empty
        # table, concluded the frames hold nothing, and GUESSED a threshold.
        # Make the next_step explicit so no caller treats silence as evidence.
        image_specs = [s for s in datasource_specs if str(s.get("type") or "").lower() == "image"]
        if image_specs:
            result["next_step_hint"] = (
                "No structured table was found in the given image(s). If the "
                "images are video frames, the needed content is configuration "
                "text or a partial view — read the frames with the Read tool "
                "directly instead of re-running extraction, and do NOT guess "
                "values that were not actually read."
            )
        else:
            result["next_step_hint"] = (
                "Extraction matched no rows. Either the question's filter does "
                "not fit the datasource (check the question's scope words: "
                "displayed/展示 subsets live in the document/video, not the "
                "database), or the criteria are too narrow — re-read the "
                "original question and adjust, or read the designated source "
                "directly."
            )

    result = dict(result)
    result.pop("extracted_csv", None)
    result.pop("extracted_artifact", None)
    result["extraction_success"] = bool(result.get("success"))
    if not result["extraction_success"]:
        result["publication"] = {"status": "not_attempted", "reason": "extraction_failed"}
        return result

    # A structured image table need not also contain query_result_data.
    try:
        artifact = extraction_result_to_csv(
            result, work_dir / "adapters" / new_run_dir_name("extraction")
        )
        if not artifact.is_file():
            raise FileNotFoundError("Extraction serializer returned no artifact file")
        if "delivery_contract" in inputs:
            from tableflow.extraction.core.delivery_contract import check_delivery
            delivery = check_delivery(artifact.parent, inputs["delivery_contract"])
            result["delivery_validation"] = delivery
            if delivery["status"] != "passed":
                result.update(success=False, error_type="delivery_contract_not_satisfied",
                              error="The table artifact was written, but declared delivery requirements are not satisfied.")
                result["publication"] = {"status": "rejected", "path": str(artifact),
                                         "reason": "delivery_contract_not_satisfied"}
                return result
        csv_path = artifact if artifact.suffix.lower() == ".csv" else artifact.with_suffix(".csv")
        result["extracted_artifact"] = context["extracted_artifact"] = str(artifact)
        if csv_path.is_file():
            result["extracted_csv"] = context["extracted_csv"] = str(csv_path)
        result["publication"] = {"status": "published", "path": str(artifact),
                                 "format": artifact.suffix.lower().lstrip(".")}
    except Exception as exc:
        logger.warning("extraction artifact publication failed: %s", exc)
        for key in ("extracted_csv", "extracted_artifact"):
            context.pop(key, None)
            result.pop(key, None)
        result.update(success=False, error_type="artifact_publication_failed",
                      error="Extraction succeeded but its table artifact could not be published.")
        result["publication"] = {"status": "failed", "error_type": type(exc).__name__}
    return result


async def run_processing_stage(
    inputs: dict[str, Any], context: dict[str, Any]
) -> dict[str, Any]:
    """Run the processing SDK. inputs: task_objective, input_paths? (else uses extracted_csv).

    Thin lifecycle wrapper: emits structured start/complete/fail stage events
    for the web UI timeline around the real implementation (same pattern as
    run_extraction_stage).
    """
    emit = _stage_emitter(context, "processing")
    objective = (
        inputs.get("task_objective")
        or inputs.get("task")
        or inputs.get("objective")
        or inputs.get("instruction")
        or ""
    )
    emit("start", "started", "正在处理数据…",
         detail=str(objective)[:120] or None,
         message_key="event.processing.start")
    try:
        result = await _run_processing_stage_impl(inputs, context, emit=emit)
    except Exception as exc:
        emit("complete", "failed", "数据处理失败",
             detail=str(exc), message_key="event.processing.failed")
        raise
    ok = bool(result.get("success"))
    detail = None
    detail_key = None
    detail_params = None
    if ok and result.get("processed_folder"):
        folder_name = Path(str(result["processed_folder"])).name
        detail = f"输出目录:{folder_name}"
        detail_key = "eventDetail.outputDir"
        detail_params = {"name": folder_name}
    elif not ok:
        detail = str(result.get("error") or result.get("publication_error") or "")[:300] or None
    emit(
        "complete",
        "completed" if ok else "failed",
        "数据处理完成" if ok else "数据处理失败",
        detail=detail,
        message_key="event.processing.done" if ok else "event.processing.failed",
        detail_key=detail_key,
        detail_params=detail_params,
    )
    return result


async def _run_processing_stage_impl(
    inputs: dict[str, Any], context: dict[str, Any], emit: Callable[..., None] = _noop_emit
) -> dict[str, Any]:
    """Run the processing SDK. inputs: task_objective, input_paths? (else uses extracted_csv)."""
    from tableflow.processing import (
        ProcessingClaudeSDKEntry, ProcessingTask, OutputArtifactContract,
    )

    """Run processing using explicit inputs or the latest extraction artifact."""
    from tableflow.processing import ProcessingClaudeSDKEntry, ProcessingTask

    work_dir = Path(context.get("work_dir", "./dataflow_runs"))
    run_id = new_run_dir_name("processing")

    global_inputs = context.get("global_inputs", {})
    input_paths = _resolve_stage_inputs(inputs, context, legacy_keys=("extracted_csv",))
    if not input_paths:
        # Webapp-driven runs keep their data inputs in global_inputs; try them
        # before the final raise (precedence: explicit args > webapp inputs >
        # artifact-bus fallbacks handled above).
        input_paths = list(
            global_inputs.get("selected_input_paths")
            or global_inputs.get("input_paths")
            or []
        )
    if not input_paths:
        raise ValueError(
            "processing stage needs input_paths or a tabular artifact produced "
            "by an earlier stage (run_extraction first, or pass input_paths)"
        )

    # Delivery and preservation requirements belong to the original caller,
    # not to the router's generated tool arguments.
    output_contract = global_inputs.get("output_artifact_contract", OutputArtifactContract())
    if isinstance(output_contract, dict):
        output_contract = OutputArtifactContract(**output_contract)
    if not isinstance(output_contract, OutputArtifactContract):
        raise ValueError("output_artifact_contract must be an OutputArtifactContract or object")
    workbook_contract = global_inputs.get("workbook_task_contract") or {}
    if not isinstance(workbook_contract, dict):
        raise ValueError("workbook_task_contract must be an object")

        extracted = context.get("extracted_csv") or context.get("extracted_artifact")
        if not extracted:
            raise ValueError("processing stage needs input_paths or an upstream extraction artifact")
        input_paths = [extracted]

    output_dir = work_dir / "processing" / run_id
    output_dir.mkdir(parents=True, exist_ok=True)

    # Accept common aliases the router may use for the objective.
    original_question = str(
        context.get("original_question")
        or context.get("task")
        or context.get("global_inputs", {}).get("current_request")
        or ""
    )
    document_context = str(context.get("semantic_context") or "")
    base_objective = (
        inputs.get("task_objective")
        or inputs.get("task")
        or inputs.get("objective")
        or inputs.get("instruction")
    )
    if not base_objective:
        raise ValueError("processing stage needs a 'task_objective' describing the transformation")
    # Preserve the caller's verbatim question and any document knowledge next
    # to the router's paraphrased objective: the paraphrase drops units,
    # filter nuances and output-format clauses that the original carries.
    objective = base_objective
    if original_question and original_question.strip() not in base_objective:
        objective = (
            f"{base_objective}\n\n[Original user question (verbatim)]\n{original_question}"
        )
    if document_context:
        objective += f"\n\n[Reference documents]\n{document_context[:8000]}"

    def _call() -> dict[str, Any]:
        task = ProcessingTask(
            task_id=run_id,
            task_objective=objective,
            input_paths=[Path(p) for p in input_paths],
            output_dir=output_dir,
            output_artifact_contract=output_contract,
            workbook_task_contract=dict(workbook_contract),
        )
        entry = ProcessingClaudeSDKEntry()
        model = inputs.get("model_name") or context.get("model_name")
        if model:
            entry.config = replace(entry.config, model_name=str(model))
        # Surface the workspace's per-tool activity on the web timeline.
        # The listener fires inside the SDK's worker thread; emit() already
        # marshals/swallows safely, so a UI failure can never break the run.
        entry.config = replace(
            entry.config, tool_listener=_processing_tool_listener(emit)
        )
        return entry.run_task(task).to_dict()

    result = await asyncio.to_thread(_call)

    if result.get("success"):
        try:
            folder = processing_output_folder(result)
            context["processed_folder"] = str(folder)
            result["processed_folder"] = str(folder)
            from . import artifacts as _artifacts

            _artifacts.publish(
                context,
                stage="processing",
                kind="folder",
                path=str(folder),
                provenance={
                    "task_objective": (inputs.get("task_objective") or "")[:400],
                    "input_paths": [str(p) for p in input_paths],
                },
            )
            context["latest_tabular_artifact"] = str(folder)
            newest = _newest_tabular_in_folder(folder)
            if newest:
                artifact = _artifacts.publish(
                    context,
                    stage="processing",
                    kind="table",
                    path=newest,
                    provenance={
                        "task_objective": (inputs.get("task_objective") or "")[:400],
                        "input_paths": [str(p) for p in input_paths],
                    },
                )
                result["artifact"] = artifact.to_dict()
                if artifact.verification.status == "suspect":
                    result["boundary_issues"] = list(artifact.verification.issues)
                context["latest_tabular_artifact"] = newest
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("processing→folder adapter failed: %s", exc)
            result["success"] = False
            result["publication_error"] = str(exc)
    return result


async def run_analysis_stage(
    inputs: dict[str, Any], context: dict[str, Any]
) -> dict[str, Any]:
    """Run the analysis SDK. inputs: data_folder? (else uses processed_folder)."""
    from tableflow.analysis import InsightEntry

    work_dir = Path(context.get("work_dir", "./dataflow_runs"))
    model = inputs.get("model_name", context.get("model_name", get_model()))

    global_inputs = context.get("global_inputs", {})
    data_folder = (
        inputs.get("data_folder")
        or context.get("processed_folder")
        or global_inputs.get("data_folder")
    )
    if not data_folder:
        # The registry lets analysis consume extraction output directly —
        # extraction→analysis without a processing hop is a valid composition.
        latest = _latest_artifact(context)
        if latest:
            data_folder = str(Path(latest).parent)
    if not data_folder:
        raise ValueError(
            "analysis stage needs data_folder or a tabular artifact produced "
            "by an earlier stage (run_extraction / run_processing first)"
        )

    question = (
        inputs.get("question")
        or inputs.get("task")
        or inputs.get("objective")
        or global_inputs.get("current_request")
        or context.get("task")
        or ""
    )
    # Same handoff-loss guard as extraction/processing: the router paraphrases
    # when composing calls, and the paraphrase drops the very clauses the
    # answer depends on. Carry the verbatim question next to it.
    original_question = str(
        context.get("original_question")
        or context.get("task")
        or global_inputs.get("current_request")
        or ""
    )
    effective_question = str(question)
    if original_question:
        if effective_question and original_question.strip() not in effective_question:
            effective_question = (
                f"{effective_question}\n\n[Original user question (verbatim)]\n{original_question}"
            )
        elif not effective_question:
            effective_question = original_question
    progress_callback = context.get("progress_callback")

    def _call() -> dict[str, Any]:
        entry = InsightEntry(
            model_name=model,
            base_savedir=str(work_dir / "analysis"),
            # Delivery is inferred from the current user request inside the
            # analysis stage. The outer router must not silently turn a chat
            # answer into a report while retrying or summarizing.
            output_mode="auto",
        )
        return entry.analyze_folder(
            str(data_folder),
            question=effective_question,
            progress_callback=progress_callback,
        )

    result = await asyncio.to_thread(_call)
    if isinstance(result, dict) and not result.get("success"):
        # An unreadable folder is a dead end, not "no answer" — measured
        # (task_398): router pointed analysis at the video-frames folder, got
        # "no input files", and proceeded to GUESS the video's threshold.
        error_text = str(result.get("error") or "").lower()
        if "no input files" in error_text or "no readable" in error_text:
            result["next_step_hint"] = (
                "The given folder holds no files this stage can read. If the "
                "needed criteria/configuration live in a video or images, do "
                "NOT guess: read the video frames directly with the Read tool, "
                "or point analysis at the document folder, then apply the "
                "exact values you read via run_processing."
            )
    return result


async def run_visualization_stage(
    inputs: dict[str, Any], context: dict[str, Any]
) -> dict[str, Any]:
    """Run the conversation visualization stage.

    Thin lifecycle wrapper: emits structured start/complete/fail stage events
    for the web UI timeline around the real implementation (same pattern as
    run_extraction_stage).
    """
    emit = _stage_emitter(context, "visualization")
    task_text = (
        inputs.get("task")
        or inputs.get("instruction")
        or inputs.get("objective")
        or inputs.get("question")
        or ""
    )
    emit("start", "started", "正在生成图表…",
         detail=str(task_text)[:120] or None,
         message_key="event.visualization.start")
    try:
        result = await _run_visualization_stage_impl(inputs, context, emit=emit)
    except Exception as exc:
        emit("complete", "failed", "图表生成失败",
             detail=str(exc), message_key="event.visualization.failed")
        raise
    ok = bool(result.get("success"))
    if ok and result.get("recommend_only"):
        emit("complete", "completed", "已返回图表建议",
             detail="请求不够明确,返回推荐方案待确认",
             message_key="event.visualization.recommendOnly",
             detail_key="eventDetail.ambiguous")
    else:
        detail = None
        detail_key = None
        detail_params = None
        chart = result.get("chart") or {}
        chart_type = (result.get("llm_plan") or {}).get("chart_type") or chart.get("chart_type")
        if ok and chart_type:
            detail = f"图表类型:{chart_type}"
            detail_key = "eventDetail.chartType"
            detail_params = {"type": str(chart_type)}
        elif not ok:
            detail = str(result.get("error") or "")[:300] or None
        emit(
            "complete",
            "completed" if ok else "failed",
            "图表生成完成" if ok else "图表生成失败",
            detail=detail,
            message_key="event.visualization.done" if ok else "event.visualization.failed",
            detail_key=detail_key,
            detail_params=detail_params,
        )
    return result


async def _run_visualization_stage_impl(
    inputs: dict[str, Any], context: dict[str, Any], emit: Callable[..., None] = _noop_emit
) -> dict[str, Any]:
    """Run the conversation visualization stage.

    Preview endpoints use the fast rule-based service directly. This system
    stage is for conversation turns: it can ask an LLM to plan a suitable chart
    from the user's concrete request, then renders the chart deterministically.
    """
    from tableflow.visualization import (
        build_preview,
        plan_chart_with_llm,
        recommend_charts,
        render_echarts_visualization,
        render_chart,
    )

    logger.info("visualization start: source=%s, mode=%s", inputs.get("path") or "auto", inputs.get("mode", "conversation"))

    work_dir = Path(context.get("work_dir", "./dataflow_runs"))
    model = inputs.get("model_name", context.get("model_name", get_model()))
    source = _visualization_source(inputs, context)
    task_text = (
        inputs.get("task")
        or inputs.get("instruction")
        or inputs.get("objective")
        or inputs.get("question")
        or ""
    )
    # Same handoff-loss guard as the other stages: carry the verbatim user
    # request next to the router's paraphrased planning text.
    original_question = str(
        context.get("original_question")
        or context.get("task")
        or context.get("global_inputs", {}).get("current_request")
        or ""
    )
    if original_question and original_question.strip() not in task_text:
        task_text = (
            f"{task_text}\n\n[Original user question (verbatim)]\n{original_question}"
            if task_text
            else original_question
        )
    output_dir = work_dir / "visualization" / new_run_dir_name("visualization")
    planning = str(inputs.get("planning") or inputs.get("planner") or "llm").lower()
    mode = str(inputs.get("mode") or "conversation").lower()
    use_llm = planning not in {"rule", "fast"} and mode != "quick" and bool(str(task_text).strip())

    def _load_context() -> tuple[dict[str, Any], list[dict[str, Any]]]:
        return (
            build_preview(source, workspace_root=None),
            recommend_charts(source, workspace_root=None),
        )

    logger.info("visualization loading preview: %s", source)
    emit("progress", "running", "正在加载表格预览…",
         detail=Path(source).name,
         message_key="event.visualization.loadingPreview")
    preview, recommendations = await asyncio.to_thread(_load_context)
    logger.info("visualization preview loaded: rows=%s, cols=%s, recommendations=%d",
                preview.get("rows"), preview.get("column_count"), len(recommendations))

    llm_plan: dict[str, Any] | None = None
    if use_llm:
        logger.info("visualization planning chart with LLM: task=%r", (task_text or "")[:80])
        emit("progress", "running", "正在规划图表方案…",
             message_key="event.visualization.planning")
        llm_plan = await plan_chart_with_llm(
            str(task_text),
            preview,
            recommendations,
            model_name=str(model),
        )

    explicit_chart_type = inputs.get("chart_type")
    fallback_chart_type = explicit_chart_type or _chart_type_from_text(str(task_text))
    chart_type = explicit_chart_type or (llm_plan or {}).get("chart_type") or fallback_chart_type
    x = inputs.get("x") or (llm_plan or {}).get("x")
    y = inputs.get("y") or (llm_plan or {}).get("y")
    title = inputs.get("title") or (llm_plan or {}).get("title")
    limit = inputs.get("limit") or (llm_plan or {}).get("limit") or 20
    if inputs.get("output_mode"):
        llm_plan = {**(llm_plan or {}), "output_mode": inputs.get("output_mode")}
    needs_confirmation = bool((llm_plan or {}).get("needs_confirmation")) and not explicit_chart_type
    advanced_auto = mode != "quick" and bool(str(task_text).strip())
    recommend_only = _as_bool(inputs.get("recommend_only")) or needs_confirmation or (not chart_type and not advanced_auto)

    result: dict[str, Any] = {
        "success": True,
        "source_path": source,
        "preview": preview,
        "recommendations": recommendations,
        "recommend_only": recommend_only,
        "visualization_lane": "conversation",
        "visualization_mode": (
            "conversation_llm_planned"
            if llm_plan
            else "conversation_rule_fallback"
            if use_llm
            else "conversation_rule"
        ),
        "llm_plan": llm_plan,
        "planner_message": (llm_plan or {}).get("message"),
        "planner_reason": (llm_plan or {}).get("reason"),
    }
    if recommend_only:
        logger.info("visualization recommend_only=True, skipping render")
        return result

    logger.info("visualization rendering chart: type=%s, x=%s, y=%s", chart_type, x, y)
    emit(
        "progress",
        "running",
        "正在渲染图表…",
        detail=f"类型:{chart_type}" if chart_type else None,
        message_key="event.visualization.rendering",
        detail_key="eventDetail.chartType" if chart_type else None,
        detail_params={"type": str(chart_type)} if chart_type else None,
    )
    def _render() -> dict[str, Any]:
        if mode == "quick":
            return render_chart(
                source,
                output_dir=output_dir,
                workspace_root=None,
                chart_type=str(chart_type),
                x=x,
                y=y,
                title=title,
                limit=int(limit),
            )
        return render_echarts_visualization(
            source,
            output_dir=output_dir,
            workspace_root=None,
            task=str(task_text),
            plan=llm_plan,
            chart_type=chart_type,
            x=x,
            y=y,
            title=title,
            limit=int(limit),
        )

    chart = await asyncio.to_thread(_render)
    result.update(
        {
            "chart": chart,
            "spec_path": chart["spec_path"],
        }
    )
    if chart.get("image_path"):
        result["image_path"] = chart["image_path"]
    if chart.get("echarts_option"):
        result["echarts_option"] = chart["echarts_option"]
    if result.get("image_path"):
        context["visualization_chart"] = result["image_path"]
    if result.get("spec_path"):
        context["visualization_spec"] = result["spec_path"]
    context["visualization_source"] = source
    logger.info("visualization done: chart_type=%s, recommend_only=%s", chart_type, recommend_only)
    return result


# ----------------------------------------------------------------------
# Built-in stage specs
# ----------------------------------------------------------------------

EXTRACTION_STAGE = StageSpec(
    name="extraction",
    description=(
        "Extract structured/tabular data via SQL from datasources "
        "(CSV/SQLite/Parquet), AND extract tables out of IMAGE files (a "
        "screenshot or photo of a table). Use whenever the goal is to PULL or "
        "EXTRACT a table/rows/columns out of a source — including 'extract the "
        "table from this image', 'read the table in this picture', or querying "
        "structured data. Publishes CSV or an image-table XLSX artifact for "
        "downstream stages; publication failures are reported. Optional semantic_context "
        "and output_contract pass caller requirements to the SDK. Choose this over analysis when the user wants the "
        "DATA itself, not insights about it."
    ),
    runner=run_extraction_stage,
    input_schema={
        "question": str,
        "datasource_specs": list,
        "required_columns": list,
        "semantic_context": str,
        "output_contract": dict,
        "output_contract_mode": str,
        "repair_policy_mode": str,
        "repair_max_evidence_calls": int,
        "repair_max_submissions": int,
        "delivery_contract": dict,
        "fast_model_name": str,
    },
    produces="table_data",
    consumes=None,
)

PROCESSING_STAGE = StageSpec(
    name="processing",
    description=(
        "Turn tabular data into the final answer/deliverable table by generating "
        "and executing Python in a sandbox. Use it whenever data (raw files or "
        "an upstream extracted table) needs ANY transformation beyond simple "
        "selection to become the deliverable: computing derived columns, "
        "aggregating (sums/counts/averages/group-bys), sorting, filtering on "
        "computed values, unit conversion, reshaping, deduplication, or "
        "formatting the final output. It has its own attempt/repair loop and "
        "validates the produced file. Consumes the extracted CSV if extraction "
        "ran first. Prefer it over writing your own Python whenever the "
        "calculation is more than one or two trivial lines."
    ),
    runner=run_processing_stage,
    input_schema={
        "task_objective": str,
        "input_paths": list,
    },
    produces="files",
    consumes="table_data",
)

ANALYSIS_STAGE = StageSpec(
    name="analysis",
    description=(
        "Interpret a folder of heterogeneous artifacts (CSV/Excel/JSON/SQLite/"
        "text documents) and answer a question ABOUT them with concrete "
        "results — exact criteria, thresholds, definitions, counts, or "
        "values stated explicitly (not vague prose). Its core strength is "
        "SEMANTIC INTERPRETATION: pinning down what documents/configs actually "
        "define. In a delivery task, use it as the interpreter step: e.g. "
        "'the filter threshold and grouping depth are defined in these "
        "documents — determine the EXACT values' → run_analysis, then apply "
        "those values with run_processing to materialize the deliverable. "
        "Always pass the current user request in `question`. Do NOT use it "
        "merely to read/extract a table (that is extraction) or when the task "
        "is pure tabular transformation (processing). It cannot read video "
        "frames — for video-defined criteria, read the frames with Read."
    ),
    runner=run_analysis_stage,
    input_schema={
        "data_folder": str,
        "question": str,
        "task": str,
        "objective": str,
    },
    produces="insights",
    consumes="files",
)

VISUALIZATION_STAGE = StageSpec(
    name="visualization",
    description=(
        "Conversation-triggered visualization for existing tabular artifacts. "
        "This is separate from the Web upload preview / quick chart panel: the "
        "preview panel stays fast, deterministic, and LLM-free, while this stage "
        "can use an LLM planner to understand a user's chat request and then render "
        "a controlled PNG/JSON chart artifact. Use when the user asks in chat to "
        "visualize, plot, chart, draw a bar/line/scatter/histogram, or says "
        "'可视化/画图/图表/柱状图/折线图/散点图/直方图/好看点/复杂图表/看板'. Prefer this over analysis "
        "whenever the goal is a chart/image rather than insights or a report. It "
        "can consume an upstream extracted CSV, a processed output folder, selected "
        "input_paths, artifact_paths, or latest_tabular_artifact. Pass the user's "
        "original visualization request as task/instruction so the planner can "
        "choose chart_type, x, y, title, limit, output_mode, and visual style. "
        "Conversation mode renders an ECharts JSON artifact for richer in-chat "
        "visualization; quick mode keeps the lightweight PNG renderer. If the "
        "request is ambiguous, the stage returns recommendations/confirmation "
        "instead of forcing a chart."
    ),
    runner=run_visualization_stage,
    input_schema={
        "task": str,
        "instruction": str,
        "objective": str,
        "question": str,
        "path": str,
        "input_paths": list,
        "selected_input_paths": list,
        "artifact_paths": list,
        "latest_tabular_artifact": str,
        "chart_type": str,
        "x": str,
        "y": str,
        "title": str,
        "limit": int,
        "output_mode": str,
        "mode": str,
        "planning": str,
        "planner": str,
        "recommend_only": bool,
    },
    produces="charts",
    consumes="files",
)
