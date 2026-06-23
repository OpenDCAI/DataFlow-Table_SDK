"""DataFlow Table SDK — a unified Claude Agent SDK system for table workflows.

Three specialized routes behind one natural-language entry point:
- extraction: query structured data out of datasources with SQL
- processing:  clean / reshape / transform tabular files via generated Python
- analysis:    synthesize cross-source insights from heterogeneous data

The router (DataFlowSystem) decides which routes to run and chains them.
Each route also remains usable on its own.
"""

from __future__ import annotations

# Load the user's root config.py (if present) before anything else, so the
# environment variables it sets are visible to module-level config defaults.
from .core.config import ensure_user_config as _ensure_user_config

_ensure_user_config()

from .system import DataFlowSystem, StageRegistry, StageSpec, default_registry

__all__ = ["DataFlowSystem", "StageRegistry", "StageSpec", "default_registry"]
__version__ = "0.1.0"
