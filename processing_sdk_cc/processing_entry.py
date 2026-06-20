"""Single public entry point for processing tasks.

The class names intentionally mirror the compact ``analysis/insight_entry.py``
style from DataFlow-Table_SDK: callers construct a task, create an entry, and
run the route. The underlying execution path is unchanged.
"""

from processing_sdk_cc.internal.entry import ProcessingClaudeSDKEntry, ProcessingTask
from processing_sdk_cc.internal.runtime.standalone_runner import StandaloneRunResult

__all__ = [
    "ProcessingClaudeSDKEntry",
    "ProcessingTask",
    "StandaloneRunResult",
]
