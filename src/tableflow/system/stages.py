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


# ----------------------------------------------------------------------
# Adapters between stages
# ----------------------------------------------------------------------

def extraction_result_to_csv(extraction_result: dict[str, Any], out_dir: Path) -> Path:
    """Serialize an extraction result's query_result_data to a CSV file."""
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
        raise ValueError("extraction stage needs 'datasource_specs'")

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
        "Extract structured data via SQL from datasources (CSV/SQLite/Parquet). "
        "Use when the task starts from raw datasources and a question to query. "
        "Produces a table (also written to a CSV for downstream stages)."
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
        "and synthesize cross-source insights with a Chinese summary. Use when the "
        "task asks for trends, comparisons, or insights. Consumes the processed "
        "output folder if processing ran first. Produces insights."
    ),
    runner=run_analysis_stage,
    input_schema={
        "data_folder": str,
    },
    produces="insights",
    consumes="files",
)
