"""Advisory worksheet-scope policy.

This deliberately does not infer business intent from a broad capability
classifier.  Only an explicit new-worksheet phrase can produce a
``new_sheet_only`` *advisory* mode, and any simultaneous existing-sheet edit
request makes the result unresolved.  The result is never an acceptance gate.
"""

from __future__ import annotations

from dataclasses import dataclass
import re


_NEW_SHEET = re.compile(
    r"(?:\b(?:create|add|insert)\s+(?:a\s+)?new\s+(?:worksheet|workbook\s+sheet|sheet)\b"
    r"|\bnew\s+worksheet\b|新建(?:一个)?(?:工作表|sheet)|新增(?:一个)?(?:工作表|sheet))",
    re.IGNORECASE,
)
_EXISTING_EDIT = re.compile(
    r"(?:\b(?:modify|update|edit|fill|write)\b[^.\n]{0,80}\b(?:sheet|worksheet)\b"
    r"|\b(?:in|on)\s+(?:the\s+)?[^.\n]{0,80}\b(?:sheet|worksheet)\b"
    r"|在[^。\n]{0,60}(?:表|sheet)[^。\n]{0,30}(?:修改|更新|填入|写入))",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ScopeDecision:
    mode: str
    authoritative: bool
    explicit_new_sheet: bool
    explicit_existing_edit: bool
    reason: str


def advisory_scope(task_objective: str) -> ScopeDecision:
    """Return a non-authoritative scope hint from explicit public wording."""

    text = str(task_objective or "")
    new_sheet = bool(_NEW_SHEET.search(text))
    existing_edit = bool(_EXISTING_EDIT.search(text))
    if new_sheet and not existing_edit:
        return ScopeDecision(
            "new_sheet_only",
            False,
            True,
            False,
            "explicit_new_sheet_without_existing_sheet_edit",
        )
    if new_sheet and existing_edit:
        return ScopeDecision(
            "unresolved",
            False,
            True,
            True,
            "new_sheet_and_existing_sheet_requirements_coexist",
        )
    return ScopeDecision(
        "unresolved",
        False,
        False,
        existing_edit,
        "no_explicit_new_sheet_only_request",
    )
