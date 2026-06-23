"""Full processing execution flow.

This is the one place the facade points back into the implementation runtime:
profile, replay, orchestration, hygiene, sandbox execution, finalization,
bounded repair, and trajectory writing are preserved exactly.
"""

from tableflow.processing.internal.runtime.standalone_runner import (
    AttemptResult,
    StandaloneRunResult,
    run_processing_task,
)

__all__ = ["AttemptResult", "StandaloneRunResult", "run_processing_task"]
