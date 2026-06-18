from __future__ import annotations

from pathlib import Path
from typing import Any


def profile_workbook_stub(path: str | Path) -> dict[str, Any]:
    return {
        "artifact_type": "xlsx",
        "path": str(path),
        "implemented": False,
        "reason": "P0/P1 contract_centered prototype only implements CSV/RITBench profiling.",
    }

