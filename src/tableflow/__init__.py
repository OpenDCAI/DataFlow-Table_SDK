"""DataFlow Table SDK — a unified Claude Agent SDK system for table workflows.

Specialized routes behind one natural-language entry point:
- extraction:    query structured data out of datasources with SQL
- processing:    clean / reshape / transform tabular files via generated Python
- analysis:      synthesize cross-source insights from heterogeneous data
- visualization: preview tabular artifacts and render user-requested charts

The router (DataFlowSystem) decides which routes to run and chains them.
Each route also remains usable on its own.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path


def _load_user_config() -> None:
    """Load root-level config files if present."""
    root = Path(__file__).resolve().parents[2]
    for filename in ("config.py", "config.local.py"):
        config_path = root / filename
        if not config_path.exists():
            continue
        try:
            spec = importlib.util.spec_from_file_location(
                f"_tableflow_{config_path.stem}", config_path
            )
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
        except Exception:
            pass


def _apply_credential_aliases() -> None:
    """Make DF_API_* exports visible to Claude Agent SDK as ANTHROPIC_*."""
    try:
        from .core.config import apply_credential_aliases

        apply_credential_aliases()
    except Exception:
        pass


_load_user_config()
_apply_credential_aliases()

from .system import DataFlowSystem, StageRegistry, StageSpec, default_registry  # noqa: E402

__all__ = ["DataFlowSystem", "StageRegistry", "StageSpec", "default_registry"]
__version__ = "0.1.0"
