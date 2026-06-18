"""
Utilities for chaining extraction output into the processing workflow.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Union

from tableflows.extraction.runner import ExtractionResult, ExtractionRunner
from tableflows.processing.runner import ProcessingResult, ProcessingRunner
from tableflows.analysis.runner import AnalysisResult, AnalysisRunner


@dataclass
class ExtractionProcessingResult:
    success: bool
    extraction_result: ExtractionResult
    processing_result: Optional[ProcessingResult]
    extracted_files: List[str]
    error: str = ""

    @property
    def score(self) -> float:
        """返回 processing 阶段的评分，如果没有则返回 0.0"""
        return self.processing_result.score if self.processing_result else 0.0


@dataclass
class ExtractionAnalysisResult:
    success: bool
    extraction_result: ExtractionResult
    analysis_result: Optional[AnalysisResult]
    extracted_files: List[str]
    error: str = ""


@dataclass
class ExtractionProcessingAnalysisResult:
    success: bool
    extraction_result: ExtractionResult
    processing_result: Optional[ProcessingResult]
    analysis_result: Optional[AnalysisResult]
    extracted_files: List[str]
    processed_files: List[str]
    error: str = ""

    @property
    def score(self) -> float:
        """返回 processing 阶段的评分，如果没有则返回 0.0"""
        return self.processing_result.score if self.processing_result else 0.0


class ExtractionToProcessingRunner:
    def __init__(
        self,
        extraction_runner: Optional[ExtractionRunner] = None,
        processing_runner: Optional[ProcessingRunner] = None,
    ):
        self.extraction_runner = extraction_runner or ExtractionRunner()
        self.processing_runner = processing_runner or ProcessingRunner()

    async def run(
        self,
        *,
        extraction_task: str,
        processing_task: str,
        datasource_specs: Optional[Sequence[Dict]] = None,
        input_files: Optional[Iterable[Union[str, Path]]] = None,
        extraction_task_name: str = "extraction_stage",
        processing_task_name: str = "processing_stage",
        extraction_execution_strategy: str = "smoke",
        extraction_output_dir: Optional[str] = None,
        processing_output_dir: Optional[str] = None,
        processing_eval_script: Optional[Union[str, Path]] = None,
        processing_score_rule: str = "",
    ) -> ExtractionProcessingResult:
        extraction_result = await self.extraction_runner.run(
            task=extraction_task,
            datasource_specs=datasource_specs,
            input_files=input_files,
            output_mode="data",
            data_format="csv",
            execution_strategy=extraction_execution_strategy,
            output_dir=extraction_output_dir,
            task_name=extraction_task_name,
        )

        extracted_files = [path for path in extraction_result.output_files if Path(path).suffix.lower() == ".csv"]
        if not extraction_result.success or not extracted_files:
            return ExtractionProcessingResult(
                success=False,
                extraction_result=extraction_result,
                processing_result=None,
                extracted_files=extracted_files,
                error=extraction_result.error or "Extraction stage did not produce any CSV files.",
            )

        processing_result = await self.processing_runner.run(
            input_files=extracted_files,
            task=processing_task,
            output_dir=processing_output_dir,
            eval_script=processing_eval_script,
            score_rule=processing_score_rule,
            task_name=processing_task_name,
        )

        return ExtractionProcessingResult(
            success=bool(processing_result.success),
            extraction_result=extraction_result,
            processing_result=processing_result,
            extracted_files=extracted_files,
            error="" if processing_result.success else "Processing stage failed.",
        )


class ExtractionToAnalysisRunner:
    def __init__(
        self,
        extraction_runner: Optional[ExtractionRunner] = None,
        analysis_runner: Optional[AnalysisRunner] = None,
    ):
        self.extraction_runner = extraction_runner or ExtractionRunner()
        self.analysis_runner = analysis_runner or AnalysisRunner()

    async def run(
        self,
        *,
        extraction_task: str,
        analysis_task: str,
        datasource_specs: Optional[Sequence[Dict]] = None,
        input_files: Optional[Iterable[Union[str, Path]]] = None,
        extraction_task_name: str = "extraction_stage",
        analysis_task_name: str = "analysis_stage",
        extraction_execution_strategy: str = "smoke",
        extraction_output_dir: Optional[str] = None,
        analysis_output_dir: Optional[str] = None,
    ) -> ExtractionAnalysisResult:
        extraction_result = await self.extraction_runner.run(
            task=extraction_task,
            datasource_specs=datasource_specs,
            input_files=input_files,
            output_mode="data",
            data_format="csv",
            execution_strategy=extraction_execution_strategy,
            output_dir=extraction_output_dir,
            task_name=extraction_task_name,
        )

        extracted_files = [path for path in extraction_result.output_files if Path(path).suffix.lower() == ".csv"]
        if not extraction_result.success or not extracted_files:
            return ExtractionAnalysisResult(
                success=False,
                extraction_result=extraction_result,
                analysis_result=None,
                extracted_files=extracted_files,
                error=extraction_result.error or "Extraction stage did not produce any CSV files.",
            )

        analysis_result = await self.analysis_runner.run(
            input_files=extracted_files,
            task=analysis_task,
            output_dir=analysis_output_dir,
            task_name=analysis_task_name,
        )

        return ExtractionAnalysisResult(
            success=bool(analysis_result.success),
            extraction_result=extraction_result,
            analysis_result=analysis_result,
            extracted_files=extracted_files,
            error="" if analysis_result.success else "Analysis stage failed.",
        )


class ExtractionToProcessingToAnalysisRunner:
    def __init__(
        self,
        extraction_runner: Optional[ExtractionRunner] = None,
        processing_runner: Optional[ProcessingRunner] = None,
        analysis_runner: Optional[AnalysisRunner] = None,
    ):
        self.extraction_runner = extraction_runner or ExtractionRunner()
        self.processing_runner = processing_runner or ProcessingRunner()
        self.analysis_runner = analysis_runner or AnalysisRunner()

    async def run(
        self,
        *,
        extraction_task: str,
        processing_task: str,
        analysis_task: str,
        datasource_specs: Optional[Sequence[Dict]] = None,
        input_files: Optional[Iterable[Union[str, Path]]] = None,
        extraction_task_name: str = "extraction_stage",
        processing_task_name: str = "processing_stage",
        analysis_task_name: str = "analysis_stage",
        extraction_execution_strategy: str = "smoke",
        extraction_output_dir: Optional[str] = None,
        processing_output_dir: Optional[str] = None,
        processing_eval_script: Optional[Union[str, Path]] = None,
        processing_score_rule: str = "",
        analysis_output_dir: Optional[str] = None,
    ) -> ExtractionProcessingAnalysisResult:
        # Stage 1: Extraction
        extraction_result = await self.extraction_runner.run(
            task=extraction_task,
            datasource_specs=datasource_specs,
            input_files=input_files,
            output_mode="data",
            data_format="csv",
            execution_strategy=extraction_execution_strategy,
            output_dir=extraction_output_dir,
            task_name=extraction_task_name,
        )

        extracted_files = [
            path for path in extraction_result.output_files
            if Path(path).suffix.lower() == ".csv"
        ]
        if not extraction_result.success or not extracted_files:
            return ExtractionProcessingAnalysisResult(
                success=False,
                extraction_result=extraction_result,
                processing_result=None,
                analysis_result=None,
                extracted_files=extracted_files,
                processed_files=[],
                error=extraction_result.error or "Extraction stage did not produce any CSV files.",
            )

        # Stage 2: Processing
        processing_result = await self.processing_runner.run(
            input_files=extracted_files,
            task=processing_task,
            output_dir=processing_output_dir,
            eval_script=processing_eval_script,
            score_rule=processing_score_rule,
            task_name=processing_task_name,
        )

        processed_files = processing_result.output_files if processing_result.success else []
        if not processing_result.success:
            return ExtractionProcessingAnalysisResult(
                success=False,
                extraction_result=extraction_result,
                processing_result=processing_result,
                analysis_result=None,
                extracted_files=extracted_files,
                processed_files=processed_files,
                error="Processing stage failed.",
            )

        # Stage 3: Analysis — 如果 Processing 没有产出文件，回退到 extracted_files
        analysis_input_files = processed_files or extracted_files
        analysis_result = await self.analysis_runner.run(
            input_files=analysis_input_files,
            task=analysis_task,
            output_dir=analysis_output_dir,
            task_name=analysis_task_name,
        )

        return ExtractionProcessingAnalysisResult(
            success=bool(analysis_result.success),
            extraction_result=extraction_result,
            processing_result=processing_result,
            analysis_result=analysis_result,
            extracted_files=extracted_files,
            processed_files=processed_files,
            error="" if analysis_result.success else "Analysis stage failed.",
        )
