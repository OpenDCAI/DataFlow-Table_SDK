from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import ProcessingClaudeSDKConfig
from .runtime.standalone_runner import StandaloneRunResult, run_processing_task
from tableflow.core.logging_setup import setup_logging

logger = logging.getLogger(__name__)


@dataclass
class ProcessingTask:
    task_objective: str
    input_paths: list[Path]
    output_dir: Path
    task_id: str = "task"
    score_rule: str = ""
    workbook_task_contract: dict[str, Any] = field(default_factory=dict)
    data_profiling: dict[str, Any] = field(default_factory=dict)
    # Filename used when the task text doesn't request one. Benchmark callers
    # (RITBench/SpreadsheetBench) rely on this staying "gt.csv" since their
    # offline scorers read that exact name; product callers (the system
    # router, the webapp) can pass a more descriptive default instead.
    default_output_name: str = "gt.csv"


class ProcessingClaudeSDKEntry:
    def __init__(self, config: ProcessingClaudeSDKConfig | None = None) -> None:
        setup_logging()
        self.config = config or ProcessingClaudeSDKConfig()

    def run_task(self, task: ProcessingTask) -> StandaloneRunResult:
        logger.info(
            "processing start: task_id=%s, model=%s, inputs=%d, objective=%r",
            task.task_id,
            self.config.model_name,
            len(task.input_paths),
            (task.task_objective or "")[:120],
        )
        result = asyncio.run(run_processing_task(task=task, config=self.config))
        logger.info(
            "processing done: task_id=%s, success=%s, selected_attempt=%s, attempts=%d",
            task.task_id,
            result.success,
            result.selected_attempt,
            len(result.attempts),
        )
        return result

