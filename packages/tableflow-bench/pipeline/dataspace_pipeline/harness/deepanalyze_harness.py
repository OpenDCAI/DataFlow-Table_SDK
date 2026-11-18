"""DeepAnalyze harness: official multi-round code-execution protocol."""

from __future__ import annotations

from ..task_sampling import TaskPaths
from .base import HarnessResult
from .external_common import run_external

_DEFAULT_PYTHON = (
    "/opt/homebrew/Caskroom/miniconda/base/envs/deepanalyze-eval/bin/python"
)


class DeepAnalyzeHarness:
    system = "deepanalyze"

    def run(self, task: TaskPaths, work_root) -> HarnessResult:
        return run_external(
            self.system,
            task,
            work_root,
            python_env_var="DS_DEEPANALYZE_PYTHON",
            default_python=_DEFAULT_PYTHON,
            runner_filename="deepanalyze_runner.py",
            extra_payload={"max_rounds": 20, "max_tokens": 2048},
        )
