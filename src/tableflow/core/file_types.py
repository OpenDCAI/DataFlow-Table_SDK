"""Canonical file-type suffix sets shared across the SDK.

One source of truth for which extensions count as tabular / sqlite / text /
image, so input discovery (analysis), image detection (extraction), routing
(system), and table loading (core.data_loader) all agree. ``classify_path``
returns the category names used by analysis input discovery.
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional, Union

TABULAR_SUFFIXES = {".csv", ".tsv", ".xlsx", ".xls", ".json", ".jsonl", ".ndjson", ".parquet"}
SQLITE_SUFFIXES = {".db", ".sqlite", ".sqlite3"}
TEXT_SUFFIXES = {".txt", ".md"}
# gif included: the Anthropic vision pipeline accepts image/gif and the system
# router already forwards gif inputs to extraction as image datasources.
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".bmp", ".webp", ".gif"}


def classify_path(path: Union[str, Path]) -> Optional[str]:
    """Return 'tabular' | 'sqlite' | 'text' | 'image' for a path, or None."""
    ext = Path(path).suffix.lower()
    if ext in TABULAR_SUFFIXES:
        return "tabular"
    if ext in SQLITE_SUFFIXES:
        return "sqlite"
    if ext in TEXT_SUFFIXES:
        return "text"
    if ext in IMAGE_SUFFIXES:
        return "image"
    return None
