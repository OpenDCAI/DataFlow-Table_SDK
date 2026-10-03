from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

from .config import ProcessingClaudeSDKConfig
from .runtime.standalone_runner import StandaloneRunResult, run_processing_task
from tableflow.core.logging_setup import setup_logging

logger = logging.getLogger(__name__)


class OutputArtifactKind(str, Enum):
    AUTO = "auto"
    CSV = "csv"
    WORKBOOK = "workbook"
    ANY = "any"


@dataclass(frozen=True)
class OutputArtifactContract:
    """Caller-owned delivery contract; model output cannot widen it."""

    kind: OutputArtifactKind = OutputArtifactKind.AUTO
    required_names: tuple[str, ...] = ()
    minimum_count: int = 1

    def __post_init__(self) -> None:
        object.__setattr__(self, "kind", OutputArtifactKind(self.kind))
        if not isinstance(self.required_names, (list, tuple)) or any(
            not isinstance(name, str) or not name.strip() or name in {".", ".."}
            or "/" in name or "\\" in name or Path(name).name != name
            for name in self.required_names
        ):
            raise ValueError("required output names must be basenames")
        names = tuple(dict.fromkeys(self.required_names))
        if type(self.minimum_count) is not int or self.minimum_count < 1:
            raise ValueError("minimum_count must be a positive integer")
        object.__setattr__(self, "required_names", names)
        object.__setattr__(self, "minimum_count", int(self.minimum_count))


@dataclass
class ProcessingTask:
    task_objective: str
    input_paths: list[Path]
    output_dir: Path
    task_id: str = "task"
    score_rule: str = ""
    workbook_task_contract: dict[str, Any] = field(default_factory=dict)
    data_profiling: dict[str, Any] = field(default_factory=dict)
    # Advisory filename when the public task does not request one. A Bench
    # needing a fixed filename must declare it in OutputArtifactContract;
    # product callers may supply a different suggestion without forcing format.
    default_output_name: str = "gt.csv"
    output_artifact_contract: OutputArtifactContract = field(
        default_factory=OutputArtifactContract
    )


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
