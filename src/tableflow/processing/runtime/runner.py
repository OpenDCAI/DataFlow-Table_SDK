"""Full processing execution flow.

profile, replay, orchestration, hygiene, sandbox execution, finalization,
bounded repair, and trajectory writing are preserved exactly.
"""

from .standalone_runner import (
    AttemptResult,
    StandaloneRunResult,
    run_processing_task,
)

__all__ = ["AttemptResult", "StandaloneRunResult", "run_processing_task"]
