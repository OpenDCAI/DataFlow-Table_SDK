"""Mini-SWE-Agent harness: minimal bash-only agent loop in an isolated env."""

from __future__ import annotations

from ..task_sampling import TaskPaths
from .base import HarnessResult
from .external_common import run_external

_DEFAULT_PYTHON = (
    "/opt/homebrew/Caskroom/miniconda/base/envs/miniswe-eval/bin/python"
)


class MiniSweHarness:
    system = "miniswe"

    def run(self, task: TaskPaths, work_root) -> HarnessResult:
        return run_external(
            self.system,
            task,
            work_root,
            python_env_var="DS_MINISWE_PYTHON",
            default_python=_DEFAULT_PYTHON,
            runner_filename="miniswe_runner.py",
            extra_payload={"step_limit": 60, "cost_limit": 0},
        )
