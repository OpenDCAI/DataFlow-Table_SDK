from __future__ import annotations

from .loader import namespace

_NS = namespace()
for _name, _value in _NS.items():
    if not _name.startswith("__"):
        globals()[_name] = _value

__all__ = sorted(name for name in globals() if not name.startswith("__"))

def __getattr__(name: str):
    try:
        return _NS[name]
    except KeyError as exc:
        raise AttributeError(name) from exc
