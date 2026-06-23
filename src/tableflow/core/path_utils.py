"""Unified path resolution with workspace:// alias support."""

from __future__ import annotations

import logging
from pathlib import Path

logger = logging.getLogger(__name__)

_WORKSPACE_PREFIXES = ("workspace://", "workspace:/", "/workspace/")


def resolve_path(path: str, workspace_root: Path | str | None = None) -> Path | None:
    """Resolve a path string to an absolute Path.

    Supports workspace:// aliases when workspace_root is provided. Returns None
    if the path is empty, doesn't exist, or escapes the workspace root.
    """
    if not path:
        return None

    raw = str(path).strip()
    normalized = raw.replace("\\", "/")

    if workspace_root is not None:
        root = Path(workspace_root).resolve()
        alias_relative: str | None = None
        for prefix in _WORKSPACE_PREFIXES:
            if normalized.startswith(prefix):
                alias_relative = normalized[len(prefix):]
                break
        if normalized in ("/workspace", "workspace:"):
            alias_relative = ""

        if alias_relative is not None:
            candidate = (root / alias_relative).resolve()
        else:
            raw_path = Path(raw)
            candidate = raw_path.resolve() if raw_path.is_absolute() else (root / raw_path).resolve()

        try:
            candidate.relative_to(root)
        except ValueError:
            logger.warning("Path %r escapes workspace root %r", path, workspace_root)
            return None
    else:
        candidate = Path(raw).expanduser().resolve()

    return candidate if candidate.exists() else None
