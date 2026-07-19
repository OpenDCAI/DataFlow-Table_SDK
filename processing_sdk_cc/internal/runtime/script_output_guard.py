from __future__ import annotations


FUTURE_INTENT_PATTERNS: tuple[str, ...] = (
    "let me profile",
    "let me inspect",
    "i will inspect",
    "i will profile",
    "i'll inspect",
    "i'll profile",
    "i'll work through",
    "i will work through",
    "before writing the script",
    "before synthesizing the script",
    "need to inspect",
    "first profile",
    "first inspect",
)

PYTHON_SCRIPT_STRUCTURE_PATTERNS: tuple[str, ...] = (
    "import ",
    "from ",
    "def ",
    "argparse",
    "pd.read_csv",
    "read_excel",
    "load_workbook",
    "to_csv",
    "save(",
    "if __name__",
)


def looks_like_future_intent_output(text: str) -> bool:
    """Return true for short plan-only prose that should have been a script."""
    normalized = " ".join(str(text or "").strip().lower().split())
    if not normalized:
        return False
    has_future_intent = any(pattern in normalized for pattern in FUTURE_INTENT_PATTERNS)
    if not has_future_intent:
        return False
    has_script_structure = any(pattern in normalized for pattern in PYTHON_SCRIPT_STRUCTURE_PATTERNS)
    if has_script_structure:
        return False
    return len(normalized) <= 1200
