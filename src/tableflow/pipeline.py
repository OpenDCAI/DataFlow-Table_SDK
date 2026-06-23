"""End-to-end pipeline that chains the three DataFlow SDK modules.

Usage (full pipeline):
    pipeline = DataFlowPipeline(work_dir="./runs")
    result = pipeline.run_all(
        question="List total sales per customer in 2024",
        datasource_specs=[{"type": "csv", "connection_config": {"file_path": "orders.csv"}}],
        process_objective="Rank customers by total sales descending, save to gt.csv",
    )

Usage (individual stages):
    from tableflow.extraction import ExtractionEntry
    from tableflow.processing import ProcessingClaudeSDKEntry, ProcessingTask
    from tableflow.analysis import InsightEntry
"""

from __future__ import annotations

import logging
import uuid
from pathlib import Path
from typing import Any, Sequence

import pandas as pd

logger = logging.getLogger(__name__)


class DataFlowPipeline:
    """Chain Extraction → Processing → Analysis with automatic data handoff."""

    def __init__(self, work_dir: str | Path = "./pipeline_runs") -> None:
        self.work_dir = Path(work_dir)
        self._extraction_result: dict[str, Any] | None = None
        self._processing_result: Any | None = None
        self._run_id: str = uuid.uuid4().hex[:8]

    # ------------------------------------------------------------------
    # Stage 1: SQL extraction
    # ------------------------------------------------------------------

    def extract(
        self,
        question: str,
        datasource_specs: Sequence[dict[str, Any]],
        required_columns: Sequence[str] | None = None,
        model_name: str = "claude-sonnet-4-6",
    ) -> "DataFlowPipeline":
        """Run ExtractionEntry and cache the result."""
        from tableflow.extraction import ExtractionEntry

        entry = ExtractionEntry(model_name=model_name, base_savedir=str(self.work_dir / "extraction"))
        self._extraction_result = entry.extract(
            question=question,
            datasource_specs=list(datasource_specs),
            required_columns=list(required_columns) if required_columns else None,
        )
        if not self._extraction_result.get("success"):
            raise RuntimeError(
                f"Extraction failed: {self._extraction_result.get('error', 'unknown error')}"
            )
        logger.info("Extraction succeeded (%d rows)", self._extraction_result.get("query_result_data", {}).get("row_count", 0))
        return self

    # ------------------------------------------------------------------
    # Adapter: extraction result → CSV file for processing
    # ------------------------------------------------------------------

    def _extraction_to_csv(self) -> Path:
        """Serialize extraction query_result_data to a CSV file."""
        if self._extraction_result is None:
            raise RuntimeError("call extract() before process()")
        data = self._extraction_result.get("query_result_data")
        if not data:
            raise RuntimeError("Extraction result contains no query_result_data")
        df = pd.DataFrame(data["data"], columns=data["columns"])
        out_dir = self.work_dir / "adapters" / self._run_id
        out_dir.mkdir(parents=True, exist_ok=True)
        csv_path = out_dir / "extracted.csv"
        df.to_csv(csv_path, index=False)
        logger.info("Serialized extraction result to %s", csv_path)
        return csv_path

    # ------------------------------------------------------------------
    # Stage 2: table processing
    # ------------------------------------------------------------------

    def process(
        self,
        task_objective: str,
        input_csv: Path | None = None,
    ) -> "DataFlowPipeline":
        """Run ProcessingClaudeSDKEntry.

        If input_csv is None and extract() was called, uses the extraction output.
        """
        from tableflow.processing import ProcessingClaudeSDKEntry, ProcessingTask

        if input_csv is None:
            input_csv = self._extraction_to_csv()

        output_dir = self.work_dir / "processing" / self._run_id
        output_dir.mkdir(parents=True, exist_ok=True)

        task = ProcessingTask(
            task_id=self._run_id,
            task_objective=task_objective,
            input_paths=[input_csv],
            output_dir=output_dir,
        )
        entry = ProcessingClaudeSDKEntry()
        self._processing_result = entry.run_task(task)

        if not self._processing_result.success:
            raise RuntimeError(
                f"Processing failed at attempt {self._processing_result.selected_attempt}"
            )
        logger.info("Processing succeeded (run_dir=%s)", self._processing_result.run_dir)
        return self

    # ------------------------------------------------------------------
    # Adapter: processing output dir → analysis input folder
    # No conversion needed; analysis scans the folder automatically.
    # ------------------------------------------------------------------

    def _processing_output_folder(self) -> Path:
        if self._processing_result is None:
            raise RuntimeError("call process() before analyze()")
        idx = self._processing_result.selected_attempt
        folder = Path(self._processing_result.run_dir) / "attempts" / f"attempt_{idx}" / "output"
        if not folder.exists():
            raise RuntimeError(f"Processing output folder not found: {folder}")
        return folder

    # ------------------------------------------------------------------
    # Stage 3: insight analysis
    # ------------------------------------------------------------------

    def analyze(
        self,
        data_folder: Path | str | None = None,
        model_name: str = "claude-sonnet-4-6",
    ) -> dict[str, Any]:
        """Run InsightEntry.analyze_folder and return the result dict.

        If data_folder is None and process() was called, uses the processing output.
        """
        from tableflow.analysis import InsightEntry

        if data_folder is None:
            data_folder = self._processing_output_folder()

        entry = InsightEntry(
            model_name=model_name,
            base_savedir=str(self.work_dir / "analysis"),
        )
        result = entry.analyze_folder(str(data_folder))
        logger.info("Analysis complete: %d insights", len(result.get("synthesized_insights", [])))
        return result

    # ------------------------------------------------------------------
    # Convenience: run all three stages in sequence
    # ------------------------------------------------------------------

    def run_all(
        self,
        question: str,
        datasource_specs: Sequence[dict[str, Any]],
        process_objective: str,
        required_columns: Sequence[str] | None = None,
        extraction_model: str = "claude-sonnet-4-6",
        analysis_model: str = "claude-sonnet-4-6",
    ) -> dict[str, Any]:
        """Extract → Process → Analyze in one call. Returns the analysis result dict."""
        return (
            self.extract(question, datasource_specs, required_columns, model_name=extraction_model)
                .process(process_objective)
                .analyze(model_name=analysis_model)
        )
