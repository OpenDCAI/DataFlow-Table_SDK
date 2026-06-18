"""
Strategy utility functions

Tool argument normalization and filename matching utilities.
"""

import difflib
from typing import Any, List, Optional


def _get_tool_expected_keys(tool: Any) -> set:
    """Best-effort extraction of a LangChain tool's expected argument keys."""
    schema = getattr(tool, "args_schema", None)
    if schema is None:
        return set()
    fields = getattr(schema, "model_fields", None)
    if fields is None:
        fields = getattr(schema, "__fields__", None)
    if not fields:
        return set()
    return set(fields.keys())


def _normalize_tool_args(tool: Any, tool_args: Any) -> Any:
    """Normalize common alias keys (e.g. path/query) to a tool's expected keys."""
    if not isinstance(tool_args, dict):
        return tool_args

    expected = _get_tool_expected_keys(tool)
    normalized = dict(tool_args)

    def _alias(src: str, dst: str) -> None:
        if src in normalized and dst not in normalized and (not expected or dst in expected):
            normalized[dst] = normalized[src]

    _alias("path", "directory")
    _alias("query", "pattern")

    return normalized


def _pick_allowed_filename(description: str, requested_basename: str, allowed: List[str]) -> Optional[str]:
    """Pick a filename from `allowed` when planner invented/mistyped a name.

    Strategy: close-match basename -> keyword heuristics -> first .py file -> first allowed.
    """
    if not allowed:
        return None

    requested_basename = (requested_basename or "").strip()
    description_l = (description or "").lower()

    if requested_basename:
        guess = difflib.get_close_matches(requested_basename, allowed, n=1, cutoff=0.6)
        if guess:
            return guess[0]

    preferred = [
        ("base_agent", "base_agent.py"),
        ("execution_config", "execution_config.py"),
        ("factory", "factory.py"),
        ("strategy", "strategies.py"),
        ("config", "configs.py"),
        ("registry", "registry.py"),
        ("plan", "plan_utils.py"),
        ("__init__", "__init__.py"),
        ("readme", "README.md"),
        ("documentation", "documentation.md"),
    ]
    for kw, fname in preferred:
        if kw in description_l and fname in allowed:
            return fname

    for fname in allowed:
        if fname.endswith(".py") and fname != "__init__.py":
            return fname

    return allowed[0]


__all__ = [
    '_get_tool_expected_keys',
    '_normalize_tool_args',
    '_pick_allowed_filename',
]
