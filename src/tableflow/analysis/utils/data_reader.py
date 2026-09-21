"""Discover and classify input files inside a flag folder.

Categories recognised by the SDK pipeline:
    - tabular: csv / xlsx / xls / json / jsonl / ndjson / parquet
    - sqlite : .db / .sqlite / .sqlite3
    - text   : .txt / .md
    - image  : .png / .jpg / .jpeg / .bmp / .webp
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..config import META_FILENAMES, OUTPUT_SUBDIR

TABULAR_EXTS = {".csv", ".tsv", ".xlsx", ".xls", ".json", ".jsonl", ".ndjson", ".parquet"}
SQLITE_EXTS = {".db", ".sqlite", ".sqlite3"}
TEXT_EXTS = {".txt", ".md"}
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".bmp", ".webp"}


@dataclass
class InputItem:
    path: str
    name: str
    category: str  # tabular | sqlite | text | image
    size_bytes: int = 0
    extra: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "path": self.path,
            "name": self.name,
            "category": self.category,
            "size_bytes": self.size_bytes,
            "extra": self.extra,
        }


def classify_path(path: str) -> Optional[str]:
    ext = Path(path).suffix.lower()
    if ext in TABULAR_EXTS:
        return "tabular"
    if ext in SQLITE_EXTS:
        return "sqlite"
    if ext in TEXT_EXTS:
        return "text"
    if ext in IMAGE_EXTS:
        return "image"
    return None


def resolve_flag_dir(data_folder: str) -> Path:
    """Pick the directory that actually holds outputs.

    The benchmark layout is `<flag>/output/*` but a caller may pass either the
    flag root or the output dir directly. We prefer the `output/` subdir when
    present.
    """
    p = Path(data_folder)
    out = p / OUTPUT_SUBDIR
    if out.exists() and out.is_dir():
        return out
    return p


def read_meta_info(data_folder: str) -> Dict[str, Any]:
    root = Path(data_folder)
    candidates: List[Path] = []
    for name in META_FILENAMES:
        candidates.append(root / name)
        candidates.append(root.parent / name)
    for c in candidates:
        if c.exists():
            try:
                with open(c, "r", encoding="utf-8") as fh:
                    return json.load(fh)
            except Exception:
                continue
    return {}


def list_inputs(data_folder: str) -> List[InputItem]:
    out_dir = resolve_flag_dir(data_folder)
    items: List[InputItem] = []
    if not out_dir.exists():
        return items
    for entry in sorted(out_dir.iterdir()):
        if not entry.is_file():
            continue
        cat = classify_path(str(entry))
        if cat is None:
            continue
        try:
            size = entry.stat().st_size
        except OSError:
            size = 0
        items.append(
            InputItem(
                path=str(entry),
                name=entry.name,
                category=cat,
                size_bytes=size,
            )
        )
    return items


def split_by_category(items: List[InputItem]) -> Dict[str, List[InputItem]]:
    buckets: Dict[str, List[InputItem]] = {
        "tabular": [],
        "sqlite": [],
        "text": [],
        "image": [],
    }
    for it in items:
        buckets.setdefault(it.category, []).append(it)
    return buckets


def folder_signature(data_folder: str) -> Tuple[str, Dict[str, Any]]:
    """Human-readable name + meta dict for logging."""
    p = Path(data_folder)
    flag_name = p.name
    if flag_name == OUTPUT_SUBDIR:
        flag_name = p.parent.name
    return flag_name, read_meta_info(data_folder)
