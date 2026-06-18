"""Public entry points for the table processing workflow.

The package keeps imports lazy so offline tools such as experiment summaries can
load submodules without initializing the full workflow stack.
"""

from __future__ import annotations

from importlib import import_module
from typing import Any


_LAZY_EXPORTS = {
    "run": ("tableflows.processing.runner", "run"),
    "ProcessingRunner": ("tableflows.processing.runner", "ProcessingRunner"),
    "ProcessingConfig": ("tableflows.processing.runner", "ProcessingConfig"),
    "ProcessingResult": ("tableflows.processing.runner", "ProcessingResult"),
    "ProcessingWorkflow": ("tableflows.processing.workflow", "ProcessingWorkflow"),
    "TableState": ("tableflows.processing.state", "TableState"),
    "TableRequest": ("tableflows.processing.state", "TableRequest"),
    "Debugger": ("tableflows.processing.agent", "Debugger"),
    "Decompositer": ("tableflows.processing.agent", "Decompositer"),
    "Generator": ("tableflows.processing.agent", "Generator"),
    "IntentUnderstanding": ("tableflows.processing.agent", "IntentUnderstanding"),
    "DataProfiling": ("tableflows.processing.agent", "DataProfiling"),
    "Summarizer": ("tableflows.processing.agent", "Summarizer"),
    "run_sdk_processing_workflow": ("tableflows.processing.sdk_runtime", "run_sdk_processing_workflow"),
    "SDKProcessingConfig": ("tableflows.processing.sdk_runtime", "SDKProcessingConfig"),
}

__all__ = list(_LAZY_EXPORTS)


def __getattr__(name: str) -> Any:
    if name not in _LAZY_EXPORTS:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = _LAZY_EXPORTS[name]
    value = getattr(import_module(module_name), attr_name)
    globals()[name] = value
    return value
