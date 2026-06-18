from __future__ import annotations

from typing import Any, Dict, Sequence

from tableflows.extraction.utils.native_engine import (
    build_native_schema_text,
    infer_native_join_hints,
)


def build_schema_context(datasource_specs: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    schema_text = build_native_schema_text(datasource_specs)
    join_hints = infer_native_join_hints(datasource_specs)
    return {
        "schema_text": schema_text,
        "join_hints": join_hints,
    }
