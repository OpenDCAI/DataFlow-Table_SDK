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
import uuid
from pathlib import Path
from typing import Any

import pandas as pd

from .registry import StageSpec

logger = logging.getLogger(__name__)

_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".bmp", ".webp", ".gif"}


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

        out_dir.mkdir(parents=True, exist_ok=True)
        xlsx_path = render_xlsx(structured, out_dir / "extracted.xlsx")
        # also emit a flat CSV for downstream stages / quick preview
        try:
            render_csv(structured, out_dir / "extracted.csv")
        except Exception as exc:  # pragma: no cover - convenience only
            logger.warning("extracted.csv (companion) render failed: %s", exc)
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


# ----------------------------------------------------------------------
# Stage runners
# ----------------------------------------------------------------------

async def run_extraction_stage(
    inputs: dict[str, Any], context: dict[str, Any]
) -> dict[str, Any]:
    """Run the extraction SDK. inputs: question, datasource_specs, required_columns?."""
    from tableflow.extraction import ExtractionEntry

    work_dir = Path(context.get("work_dir", "./dataflow_runs"))
    model = inputs.get("model_name", context.get("model_name", "claude-sonnet-4-6"))

    question = inputs.get("question") or inputs.get("task") or inputs.get("query")
    if not question:
        raise ValueError("extraction stage needs a 'question' to query the datasources")
    datasource_specs = inputs.get("datasource_specs")
    if not datasource_specs:
        # The webapp router supplies bare file paths, not structured specs.
        # Infer specs from input_paths so extraction works from a path list
        # (covers image-table extraction, where input is a .png/.jpg).
        global_inputs = context.get("global_inputs", {})
        raw_paths = (
            inputs.get("input_paths")
            or global_inputs.get("input_paths")
            or []
        )
        datasource_specs = _specs_from_paths(list(raw_paths))
    if not datasource_specs:
        raise ValueError("extraction stage needs 'datasource_specs' or usable 'input_paths'")

    def _call() -> dict[str, Any]:
        entry = ExtractionEntry(model_name=model, base_savedir=str(work_dir / "extraction"))
        return entry.extract(
            question=question,
            datasource_specs=datasource_specs,
            required_columns=inputs.get("required_columns"),
        )

    result = await asyncio.to_thread(_call)

    # Publish the extracted table as a CSV so downstream stages can consume it.
    if result.get("success") and result.get("query_result_data"):
        try:
            csv_path = extraction_result_to_csv(
                result, work_dir / "adapters" / uuid.uuid4().hex[:8]
            )
            context["extracted_csv"] = str(csv_path)
            result["extracted_csv"] = str(csv_path)
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("extraction→csv adapter failed: %s", exc)
    return result


async def run_processing_stage(
    inputs: dict[str, Any], context: dict[str, Any]
) -> dict[str, Any]:
    """Run the processing SDK. inputs: task_objective, input_paths? (else uses extracted_csv)."""
    from tableflow.processing import ProcessingClaudeSDKEntry, ProcessingTask

    work_dir = Path(context.get("work_dir", "./dataflow_runs"))
    run_id = uuid.uuid4().hex[:8]

    input_paths = inputs.get("input_paths")
    if not input_paths:
        extracted = context.get("extracted_csv")
        if not extracted:
            raise ValueError("processing stage needs input_paths or an upstream extracted_csv")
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
    model = inputs.get("model_name", context.get("model_name", "claude-sonnet-4-6"))

    data_folder = inputs.get("data_folder") or context.get("processed_folder")
    if not data_folder:
        raise ValueError("analysis stage needs data_folder or an upstream processed_folder")

    def _call() -> dict[str, Any]:
        entry = InsightEntry(model_name=model, base_savedir=str(work_dir / "analysis"))
        return entry.analyze_folder(str(data_folder))

    return await asyncio.to_thread(_call)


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
        "structured data. Produces a table (also written to a CSV for "
        "downstream stages). Choose this over analysis when the user wants the "
        "DATA itself, not insights about it."
    ),
    runner=run_extraction_stage,
    input_schema={
        "question": str,
        "datasource_specs": list,
        "required_columns": list,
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
        "and synthesize cross-source INSIGHTS with a Chinese summary report. Use "
        "ONLY when the task asks for trends, comparisons, conclusions, or insights "
        "ABOUT the data. Do NOT use this merely to read or extract a table from an "
        "image — that is extraction. Consumes the processed output folder if "
        "processing ran first. Produces an insight report."
    ),
    runner=run_analysis_stage,
    input_schema={
        "data_folder": str,
    },
    produces="insights",
    consumes="files",
)
