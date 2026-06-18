"""Claude Agent SDK processing route facade.

This package gives the existing SDK-only processing runtime a small, runnable
subproject boundary. The implementation intentionally delegates to
``tableflows.processing.sdk_runtime`` so benchmark behavior stays aligned with
the evaluated route.
"""

from .config import DATASET_PRESETS, ProcessingSDKCCConfig
from .entry import ProcessingSDKEntry, RunResult

__all__ = [
    "DATASET_PRESETS",
    "ProcessingSDKCCConfig",
    "ProcessingSDKEntry",
    "RunResult",
]
