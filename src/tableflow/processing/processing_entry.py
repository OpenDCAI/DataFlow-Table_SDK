"""Single public entry point for processing tasks.

The class names intentionally mirror the compact ``analysis/insight_entry.py``
style from DataFlow-Table_SDK: callers construct a task, create an entry, and
run the route. The underlying execution path is unchanged.
"""

from tableflow.processing.internal.entry import ProcessingClaudeSDKEntry, ProcessingTask
from tableflow.processing.internal.runtime.standalone_runner import StandaloneRunResult

__all__ = [
    "ProcessingClaudeSDKEntry",
    "ProcessingTask",
    "StandaloneRunResult",
]
