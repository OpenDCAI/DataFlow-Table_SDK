"""Opt-in SheetCopilot compatibility guidance for the existing Our adapter."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .adapters import AgentAdapter
    from .contracts import AdapterOutcome, AdapterRequest


SHEETCOPILOT_COMPAT_CONTRACT = "sheetcopilot.tableflow-object-guidance.v1"

# This names existing TableFlow operations; it does not encode answer files or
# add another semantic guard/planner.
SHEETCOPILOT_OBJECT_GUIDANCE = """\
SheetCopilot object guidance (use only when the task requires it):
- Preserve the workbook unless the task explicitly asks for a change.
- Inspect the relevant sheet/range before editing and use exact sheet names.
- A requested pivot means create a real pivot object with `w.pivot`; do not
  replace it with a pasted summary table.
- A requested chart means create a real chart with `w.chart` and bind its
  series to the requested ranges; do not emulate it with cell values.
- Use `w.format` for requested static or conditional formatting. Keep writes
  bounded to the cells/ranges needed by the task.
- If none of these objects is requested, use the simplest correct script and
  finish normally.
"""


def augment_sheetcopilot_objective(objective: str) -> str:
    """Append the opt-in note once, without changing the public task text."""

    original = str(objective or "")
    text = original.strip()
    if not text:
        raise ValueError("SheetCopilot objective must not be empty")
    if SHEETCOPILOT_OBJECT_GUIDANCE.strip() in text:
        return original
    return f"{text}\n\n{SHEETCOPILOT_OBJECT_GUIDANCE}"


class SheetCopilotCompatAdapter:
    """Delegate to ``OurAdapter`` with a minimal SheetCopilot object note.

    The SDK, sandbox, candidate policy, provider proxy and scorer are unchanged.
    This class is opt-in so existing ``backend=our`` results remain frozen.
    """

    name = "our_sheetcopilot_compat"

    def __init__(self, delegate: "AgentAdapter | None" = None) -> None:
        self._delegate: Any = delegate

    def run(self, request: "AdapterRequest") -> "AdapterOutcome":
        if self._delegate is None:
            # Lazy import keeps objective rendering usable in offline tooling
            # without requiring the installed TableFlow SDK.
            from .adapters import OurAdapter

            self._delegate = OurAdapter()
        objective = request.module_objective or request.case.instruction
        guided_request = replace(
            request,
            module_objective=augment_sheetcopilot_objective(objective),
            module_objective_contract=SHEETCOPILOT_COMPAT_CONTRACT,
        )
        outcome = self._delegate.run(guided_request)
        outcome.metadata.update(
            {
                "sheetcopilot_compat_contract": SHEETCOPILOT_COMPAT_CONTRACT,
                "sheetcopilot_object_guidance": True,
                "sheetcopilot_delegate": getattr(
                    self._delegate, "name", type(self._delegate).__name__
                ),
            }
        )
        return outcome
