"""Fail-closed selection and origin checks for frozen Processing sources."""
from __future__ import annotations

import importlib
import os
from pathlib import Path
from typing import Iterable


FROZEN_VERSION_ENV = "TABLEFLOW_PROCESSING_SDK_FROZEN_VERSION"
FROZEN_ROOT_ENV = "TABLEFLOW_PROCESSING_SDK_FROZEN_ROOT"
PROCESSING_SOURCE_ENV = "TABLEFLOW_PROCESSING_SDK_SOURCE_ROOT"
SCORER_SOURCE_ENV = "TABLEFLOW_SCORER_SDK_SOURCE_ROOT"

PROCESSING_MODULES = (
    "tableflow.processing",
    "tableflow.processing.tools.processing_tools",
    "tableflow.processing.runtime.workbook_streaming",
    "tableflow.processing.runtime.workbook_evidence_store",
    "tableflow.processing.runtime.standalone_runner",
)


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except (OSError, ValueError):
        return False


def selected_processing_source() -> Path | None:
    """Return a validated source root; an explicit frozen selection is strict."""

    version = os.getenv(FROZEN_VERSION_ENV, "").strip()
    raw_source = os.getenv(PROCESSING_SOURCE_ENV, "").strip()
    raw_frozen_root = os.getenv(FROZEN_ROOT_ENV, "").strip()
    if not version and not raw_source:
        return None
    if version and (not raw_source or not raw_frozen_root):
        raise RuntimeError(
            f"Frozen SDK {version!r} requires both {PROCESSING_SOURCE_ENV} and {FROZEN_ROOT_ENV}"
        )

    source = Path(raw_source).expanduser().resolve()
    package_root = source / "tableflow" / "processing"
    if not package_root.is_dir():
        raise RuntimeError(
            f"Selected SDK source root does not contain tableflow/processing: {source}"
        )
    if version:
        frozen_root = Path(raw_frozen_root).expanduser().resolve()
        expected_source = (frozen_root / "src").resolve()
        if source != expected_source:
            raise RuntimeError(
                f"Frozen SDK {version!r} source root does not match its version root"
            )
    return source


def verify_loaded_processing_source(
    source_root: Path | None = None,
    *,
    module_names: Iterable[str] = PROCESSING_MODULES,
) -> list[Path]:
    """Import required modules and reject mixed/root-package fallback imports."""

    source = source_root or selected_processing_source()
    if source is None:
        if os.getenv(FROZEN_VERSION_ENV, "").strip():
            # Defensive: selected_processing_source normally raises first.
            raise RuntimeError("A frozen SDK was selected without a source root")
        return []

    expected = (source / "tableflow" / "processing").resolve()
    imported_paths: list[Path] = []
    bad: list[tuple[str, str | None]] = []
    for name in module_names:
        module = importlib.import_module(name)
        module_file = getattr(module, "__file__", None)
        if not module_file:
            bad.append((name, None))
            continue
        path = Path(module_file).resolve()
        imported_paths.append(path)
        if not _inside(path, expected):
            bad.append((name, str(path)))
    if bad:
        raise RuntimeError(f"Mixed Processing SDK imports; expected {expected}: {bad}")
    return imported_paths


def selected_scoring_source() -> Path | None:
    """Validate the source root used for direct-file Excel runtime loading."""

    version = os.getenv(FROZEN_VERSION_ENV, "").strip()
    raw_source = (
        os.getenv(SCORER_SOURCE_ENV, "").strip()
        or os.getenv(PROCESSING_SOURCE_ENV, "").strip()
    )
    if version and not raw_source:
        raise RuntimeError(
            f"Frozen SDK {version!r} requires {SCORER_SOURCE_ENV} or {PROCESSING_SOURCE_ENV}"
        )
    if not raw_source:
        return None
    source = Path(raw_source).expanduser().resolve()
    if not (source / "tableflow/processing/runtime/excel_recalculation.py").is_file():
        raise RuntimeError(
            f"Selected scoring SDK does not contain the Excel runtime: {source}"
        )
    if version:
        raw_frozen_root = os.getenv(FROZEN_ROOT_ENV, "").strip()
        if not raw_frozen_root:
            raise RuntimeError(f"Frozen SDK {version!r} requires {FROZEN_ROOT_ENV}")
        frozen_root = Path(raw_frozen_root).expanduser().resolve()
        if source != (frozen_root / "src").resolve():
            raise RuntimeError(
                f"Frozen SDK {version!r} scoring source does not match its version root"
            )
    return source
