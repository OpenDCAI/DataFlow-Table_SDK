from __future__ import annotations

from pathlib import Path
from types import MappingProxyType
from typing import Any

_PARTS_DIR = Path(__file__).resolve().parent / "parts"
_NAMESPACE: dict[str, Any] | None = None

def namespace() -> dict[str, Any]:
    global _NAMESPACE
    if _NAMESPACE is not None:
        return _NAMESPACE
    ns: dict[str, Any] = {
        "__name__": "tableflow.processing.internal.runtime.workbook_public_finalizer",
        "__package__": "tableflow.processing.internal.runtime",
        "__file__": str(_PARTS_DIR),
    }
    for part in sorted(_PARTS_DIR.glob("*.py")):
        exec(compile(part.read_text(encoding="utf-8"), str(part), "exec"), ns)
    _NAMESPACE = ns
    return ns

def frozen_namespace() -> MappingProxyType[str, Any]:
    return MappingProxyType(namespace())
