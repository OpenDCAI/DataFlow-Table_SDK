"""Framework-first facade for the DataFlow Table Claude Agent SDK route.

This package keeps the public execution flow easy to read while delegating to
the battle-tested implementation in :mod:`tableflow.processing.internal`.
"""

from .config import ProcessingClaudeSDKConfig
from .processing_entry import ProcessingClaudeSDKEntry, ProcessingTask

__all__ = [
    "ProcessingClaudeSDKConfig",
    "ProcessingClaudeSDKEntry",
    "ProcessingTask",
]
