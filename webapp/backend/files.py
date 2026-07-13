"""Shared file helpers: classification, listing, and path-traversal safety."""

from __future__ import annotations

from pathlib import Path

_KIND_BY_EXT = {
    ".csv": "csv",
    ".tsv": "csv",
    ".xlsx": "excel",
    ".xls": "excel",
    ".png": "image",
    ".jpg": "image",
    ".jpeg": "image",
    ".bmp": "image",
    ".webp": "image",
    ".db": "sqlite",
    ".sqlite": "sqlite",
    ".sqlite3": "sqlite",
    ".json": "json",
    ".txt": "text",
    ".md": "text",
}


def classify(path: Path) -> str:
    """Map a file extension to a coarse kind used by the UI."""
    return _KIND_BY_EXT.get(path.suffix.lower(), "other")


def safe_resolve(base: Path, rel_path: str) -> Path:
    """Resolve ``rel_path`` against ``base`` and guarantee it stays inside.

    Raises ValueError on any attempt to escape ``base`` (path traversal).
    """
    base_resolved = base.resolve()
    candidate = (base_resolved / rel_path).resolve()
    if candidate != base_resolved and base_resolved not in candidate.parents:
        raise ValueError(f"path escapes base directory: {rel_path}")
    return candidate


def list_files(folder: Path, base: Path) -> list[dict]:
    """List files under ``folder`` as metadata dicts, paths relative to ``base``."""
    if not folder.exists():
        return []
    out: list[dict] = []
    for p in sorted(folder.rglob("*")):
        if not p.is_file():
            continue
        out.append(
            {
                "name": p.name,
                "rel_path": p.relative_to(base).as_posix(),
                "size_bytes": p.stat().st_size,
                "kind": classify(p),
            }
        )
    return out
