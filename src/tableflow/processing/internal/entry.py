from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import ProcessingClaudeSDKConfig
from .runtime.standalone_runner import StandaloneRunResult, run_processing_task


@dataclass
class ProcessingTask:
    task_objective: str
    input_paths: list[Path]
    output_dir: Path
    task_id: str = "task"
    score_rule: str = ""
    workbook_task_contract: dict[str, Any] = field(default_factory=dict)
    data_profiling: dict[str, Any] = field(default_factory=dict)


class ProcessingClaudeSDKEntry:
    def __init__(self, config: ProcessingClaudeSDKConfig | None = None) -> None:
        self.config = config or ProcessingClaudeSDKConfig()

    def run_task(self, task: ProcessingTask) -> StandaloneRunResult:
        return asyncio.run(run_processing_task(task=task, config=self.config))
