"""MetaGPT harness: DataInterpreter role in an isolated env."""

from __future__ import annotations

from ..task_sampling import TaskPaths
from .base import HarnessResult
from .external_common import run_external

_DEFAULT_PYTHON = (
    "/opt/homebrew/Caskroom/miniconda/base/envs/metagpt-eval/bin/python"
)


class MetaGPTHarness:
    system = "metagpt"

    def run(self, task: TaskPaths, work_root) -> HarnessResult:
        return run_external(
            self.system,
            task,
            work_root,
            python_env_var="DS_METAGPT_PYTHON",
            default_python=_DEFAULT_PYTHON,
            runner_filename="metagpt_runner.py",
            extra_payload={"max_turns": 60},
        )
