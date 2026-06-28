"""DataFlow Table SDK — a unified Claude Agent SDK system for table workflows.

Three specialized routes behind one natural-language entry point:
- extraction: query structured data out of datasources with SQL
- processing:  clean / reshape / transform tabular files via generated Python
- analysis:    synthesize cross-source insights from heterogeneous data

The router (DataFlowSystem) decides which routes to run and chains them.
Each route also remains usable on its own.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path


def _load_user_config() -> None:
    """Load a root-level config.py if present (gitignored, sets env vars)."""
    config_path = Path(__file__).resolve().parents[2] / "config.py"
    if not config_path.exists():
        return
    try:
        spec = importlib.util.spec_from_file_location("_tableflow_config", config_path)
        if spec and spec.loader:
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
    except Exception:
        pass


_load_user_config()

from .system import DataFlowSystem, StageRegistry, StageSpec, default_registry  # noqa: E402

__all__ = ["DataFlowSystem", "StageRegistry", "StageSpec", "default_registry"]
__version__ = "0.1.0"
