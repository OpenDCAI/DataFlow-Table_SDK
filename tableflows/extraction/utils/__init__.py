"""
Extraction utilities and engines.
"""

from tableflows.extraction.utils.datasource_registry import (
    normalize_datasource_specs,
    build_datasource_summary,
    resolve_primary_datasource_id,
)
from tableflows.extraction.utils.native_engine import run_native_extraction
from tableflows.extraction.utils.smoke_engine import run_smoke_extraction
from tableflows.extraction.utils.smart_engine import run_smart_extraction

__all__ = [
    "normalize_datasource_specs",
    "build_datasource_summary",
    "resolve_primary_datasource_id",
    "run_native_extraction",
    "run_smoke_extraction",
    "run_smart_extraction",
]
