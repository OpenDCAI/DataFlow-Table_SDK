"""DataFlow unified system layer.

High-level natural-language entry that routes a task across extraction,
processing, analysis, and visualization stages. Each module remains
independently usable via its own Entry; this layer adds automatic routing and
batch parallelism.
"""

from __future__ import annotations

from .registry import StageRegistry, StageSpec, default_registry
from .system import DataFlowSystem

__all__ = ["DataFlowSystem", "StageRegistry", "StageSpec", "default_registry"]
