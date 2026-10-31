"""Stage runners that wrap each module's public Entry.

Each runner is async so it can be awaited from the router agent's async tools
and run concurrently in run_batch. The underlying module Entries are synchronous
(they call asyncio.run internally), so we run them via asyncio.to_thread — this
gives each Entry its own event loop in a worker thread, avoiding the
"event loop already running" clash with the router agent's loop, while reusing
each module's full pipeline (sub-agents, hygiene, finalizers) unchanged.

The two adapters (extraction→csv, processing→folder) are the canonical
implementations used by the system router.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

import pandas as pd

from .registry import StageSpec
from tableflow.core.config import get_model
from tableflow.core.naming import new_run_dir_name

logger = logging.getLogger(__name__)

_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".bmp", ".webp", ".gif"}
_TABULAR_SUFFIXES = {".csv", ".tsv", ".xlsx", ".xls", ".json", ".jsonl", ".ndjson", ".parquet"}
_EXTRACTION_DATASOURCE_TYPES = {"csv", "parquet", "sqlite", "image"}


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
        if suffix in _IMAGE_SUFFIXES:
            specs.append({
                "name": name,
                "type": "image",
                "connection_config": {"file_path": str(p.resolve())},
            })
        elif suffix in {".sqlite", ".db", ".sqlite3"}:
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
    """Locate the output folder of the accepted processing attempt."""
    run_dir = processing_result.get("run_dir")
    idx = processing_result.get("selected_attempt")
    if not run_dir or idx is None:
        raise ValueError("processing result missing run_dir / selected_attempt")
    folder = Path(run_dir) / "attempts" / f"attempt_{idx}" / "output"
    if not folder.exists():
        raise ValueError(f"processing output folder not found: {folder}")
    return folder


def _first_tabular(paths: list[str]) -> str | None:
    for raw in paths:
        p = Path(raw)
        if p.is_file() and p.suffix.lower() in _TABULAR_SUFFIXES:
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
        if p.is_file() and p.suffix.lower() in _TABULAR_SUFFIXES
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
        raise ValueError("extraction stage needs 'datasource_specs' or usable 'input_paths'")

    optional_extract = {key: inputs[key] for key in (
        "semantic_context", "output_contract", "output_contract_mode"
    ) if key in inputs}
    if "semantic_context" in optional_extract and not isinstance(optional_extract["semantic_context"], str):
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
            question=question,
            datasource_specs=datasource_specs,
            required_columns=inputs.get("required_columns"),
            **optional_extract,
        )

    result = await asyncio.to_thread(_call)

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
    """Run processing using explicit inputs or the latest extraction artifact."""
    from tableflow.processing import ProcessingClaudeSDKEntry, ProcessingTask

    work_dir = Path(context.get("work_dir", "./dataflow_runs"))
    run_id = new_run_dir_name("processing")

    input_paths = inputs.get("input_paths")
    if not input_paths:
        extracted = context.get("extracted_csv") or context.get("extracted_artifact")
        if not extracted:
            raise ValueError("processing stage needs input_paths or an upstream extraction artifact")
        input_paths = [extracted]

    output_dir = work_dir / "processing" / run_id
    output_dir.mkdir(parents=True, exist_ok=True)

    # Accept common aliases the router may use for the objective.
    objective = (
        inputs.get("task_objective")
        or inputs.get("task")
        or inputs.get("objective")
        or inputs.get("instruction")
    )
    if not objective:
        raise ValueError("processing stage needs a 'task_objective' describing the transformation")

    def _call() -> dict[str, Any]:
        task = ProcessingTask(
            task_id=run_id,
            task_objective=objective,
            input_paths=[Path(p) for p in input_paths],
            output_dir=output_dir,
            # "gt.csv" is a benchmark-scoring convention; give product users a
            # readable default when the task text doesn't name an output file.
            default_output_name="result.csv",
        )
        return ProcessingClaudeSDKEntry().run_task(task).to_dict()

    result = await asyncio.to_thread(_call)

    if result.get("success"):
        try:
            folder = processing_output_folder(result)
            context["processed_folder"] = str(folder)
            result["processed_folder"] = str(folder)
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("processing→folder adapter failed: %s", exc)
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
        raise ValueError("analysis stage needs data_folder or an upstream processed_folder")

    question = (
        inputs.get("question")
        or inputs.get("task")
        or inputs.get("objective")
        or global_inputs.get("current_request")
        or context.get("task")
        or ""
    )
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
            question=str(question),
            progress_callback=progress_callback,
        )

    return await asyncio.to_thread(_call)


async def run_visualization_stage(
    inputs: dict[str, Any], context: dict[str, Any]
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
    preview, recommendations = await asyncio.to_thread(_load_context)
    logger.info("visualization preview loaded: rows=%s, cols=%s, recommendations=%d",
                preview.get("rows"), preview.get("column_count"), len(recommendations))

    llm_plan: dict[str, Any] | None = None
    if use_llm:
        logger.info("visualization planning chart with LLM: task=%r", (task_text or "")[:80])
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
        "Transform / clean / reshape tabular files (CSV or Excel workbook) by "
        "generating and executing Python. Use when data exists as files and needs "
        "cleaning, joining, pivoting, or reformatting. Consumes the extracted CSV "
        "if extraction ran first. Produces cleaned output files."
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
        "Analyze a folder of heterogeneous data (CSV/Excel/JSON/SQLite/text/image) "
        "and answer the user's analytical question. It independently chooses the "
        "execution depth (quick/standard/expanded) and delivery format (chat/report). Always pass "
        "the current user request in `question`. Use "
        "ONLY when the task asks for trends, comparisons, conclusions, or insights "
        "ABOUT the data. Do NOT use this merely to read or extract a table from an "
        "image — that is extraction. Consumes the processed output folder if "
        "processing ran first. Produces an analytical answer and only creates a report "
        "when the current request explicitly asks for one."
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
