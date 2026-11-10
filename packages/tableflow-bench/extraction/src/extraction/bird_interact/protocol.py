"""BIRD action protocol shared by all evaluated backends."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal
import re

from .models import BirdMode, BirdTask


ActionName = Literal[
    "get_schema",
    "get_all_column_meanings",
    "get_column_meaning",
    "get_all_external_knowledge_names",
    "get_knowledge_definition",
    "get_all_knowledge_definitions",
    "ask_user",
    "execute_sql",
    "submit_sql",
]

ACTION_COSTS: dict[str, float] = {
    "get_schema": 1.0,
    "get_all_column_meanings": 1.0,
    "get_column_meaning": 0.5,
    "get_all_external_knowledge_names": 0.5,
    "get_knowledge_definition": 0.5,
    "get_all_knowledge_definitions": 1.0,
    "ask_user": 2.0,
    "execute_sql": 1.0,
    "submit_sql": 3.0,
}

class BirdActionProtocolError(ValueError):
    """An evaluated backend failed to emit a legal action after local retry."""


_METRIC_PHRASE = re.compile(
    r"\b(?:[A-Z][A-Za-z-]*(?:\s+[A-Z][A-Za-z-]*){0,3}\s+)?"
    r"(?:Index|Score|Window|Criteria|Metric|Level)\b"
)
_ACRONYM = re.compile(r"\b[A-Z]{2,}\b")
_COMMON_TECHNICAL_ACRONYMS = {"API", "CSV", "DB", "ID", "JSON", "SQL"}


def undefined_business_terms(message: str) -> list[str]:
    """Find public-query terms that normally need a business definition.

    This is a conservative, benchmark-independent guard for interactive data
    extraction. It does not decide the definition; it only asks the user for
    one when a task names a proprietary metric or an unspecified threshold.
    """
    text = str(message or "")
    terms = {match.group(0).strip() for match in _METRIC_PHRASE.finditer(text)}
    terms.update(
        acronym
        for acronym in _ACRONYM.findall(text)
        if acronym not in _COMMON_TECHNICAL_ACRONYMS
    )
    if re.search(r"\b(?:detection\s+)?thresholds?\b", text, re.IGNORECASE):
        terms.add("thresholds")
    return sorted(terms, key=str.lower)


@dataclass(frozen=True)
class BirdAction:
    name: ActionName
    arguments: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_mapping(cls, payload: dict[str, Any]) -> "BirdAction":
        name = str(payload.get("action") or "").strip()
        if name not in ACTION_COSTS:
            raise ValueError(f"Unsupported BIRD action: {name!r}")
        arguments = payload.get("arguments") or {}
        if not isinstance(arguments, dict):
            raise ValueError("BIRD action arguments must be an object.")
        if name in {"ask_user", "execute_sql", "submit_sql"} and not str(arguments.get("text") or arguments.get("sql") or "").strip():
            raise ValueError(f"BIRD action {name!r} requires text or sql.")
        metadata = payload.get("metadata") or {}
        if not isinstance(metadata, dict):
            raise ValueError("BIRD action metadata must be an object.")
        return cls(name=name, arguments=arguments, metadata=metadata)  # type: ignore[arg-type]


@dataclass
class BirdTurnState:
    mode: BirdMode
    task: BirdTask
    phase: int
    message: str
    allowed_actions: list[ActionName]
    history: list[dict[str, Any]] = field(default_factory=list)
    budget_remaining: float | None = None
    clarification_remaining: int | None = None
    # In a-interact, the runner reserves enough coins for the remaining
    # official submissions. Agents may spend only the budget above this value
    # on optional evidence gathering.
    reserved_submit_budget: float = 0.0
    submission_remaining: int | None = None
    debug_attempt: bool = False
    # Keep the phase objective separate from the latest tool response stored
    # in ``message``. Interactive agents need both to reason after a turn.
    objective: str = ""
    # Optional remaining wall-clock time for this backend-task. The runner
    # computes it; adapters use it only to avoid starting a request that would
    # exceed the shared task-level evaluation budget.
    time_remaining_seconds: float | None = None


@dataclass
class NativePhaseResult:
    """Actions executed by a CLI through the isolated BIRD MCP server."""

    actions: list[dict[str, Any]] = field(default_factory=list)
    usage: dict[str, int] = field(
        default_factory=lambda: {
            "input_tokens": 0,
            "output_tokens": 0,
            "cached_input_tokens": 0,
        }
    )
    terminal_reason: str | None = None


def a_interact_budget(task: BirdTask, patience: int = 3) -> float:
    """Match BIRD's official per-task a-Interact budget calculation.

    The ambiguity annotations are benchmark-environment inputs used only to
    calculate the official budget. They are removed before a task reaches an
    evaluated agent.
    """
    raw = task.raw
    critical = len((raw.get("user_query_ambiguity") or {}).get("critical_ambiguity") or [])
    knowledge = len(raw.get("knowledge_ambiguity") or [])
    return 6.0 + 2.0 * (critical + knowledge) + 2.0 * patience


def c_interact_clarifications(task: BirdTask, patience: int = 3) -> int:
    """Match the official per-task c-Interact clarification allowance."""
    raw = task.raw
    critical = len((raw.get("user_query_ambiguity") or {}).get("critical_ambiguity") or [])
    knowledge = len(raw.get("knowledge_ambiguity") or [])
    return critical + knowledge + patience
