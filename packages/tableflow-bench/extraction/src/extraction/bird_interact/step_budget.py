"""Task-scoped model-request budgets for localhost evaluation bridges."""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from typing import Any


_TOKEN = re.compile(r"^tf-eval-v1-(?P<limit>[1-9][0-9]?)-(?P<session>[a-f0-9]{32})$")


@dataclass
class StepBudgetState:
    limit: int
    used: int = 0
    blocked: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": True,
            "limit": self.limit,
            "used": self.used,
            "remaining": max(0, self.limit - self.used),
            "blocked": self.blocked,
            "exhausted": self.used >= self.limit,
        }


class StepBudgetRegistry:
    """Count real upstream model calls without retaining task content."""

    def __init__(self) -> None:
        self._states: dict[str, StepBudgetState] = {}
        self._lock = threading.Lock()

    @staticmethod
    def parse_limit(token: str | None) -> int | None:
        match = _TOKEN.fullmatch(token or "")
        return int(match.group("limit")) if match else None

    def reserve(self, token: str | None) -> dict[str, Any] | None:
        limit = self.parse_limit(token)
        if limit is None or token is None:
            return None
        with self._lock:
            state = self._states.setdefault(token, StepBudgetState(limit=limit))
            allowed = state.used < state.limit
            if allowed:
                state.used += 1
            else:
                state.blocked += 1
            result = state.to_dict()
            result["allowed"] = allowed
            result["final_phase"] = allowed and state.used >= max(1, state.limit - max(4, state.limit // 4) + 1)
            return result

    def status(self, token: str | None) -> dict[str, Any]:
        limit = self.parse_limit(token)
        if limit is None or token is None:
            return {"enabled": False}
        with self._lock:
            state = self._states.setdefault(token, StepBudgetState(limit=limit))
            return state.to_dict()


def bearer_token(authorization: str | None) -> str | None:
    scheme, separator, token = (authorization or "").partition(" ")
    if separator and scheme.casefold() == "bearer" and token:
        return token.strip()
    return None


def apply_final_phase_guidance(
    payload: dict[str, Any], status: dict[str, Any] | None, *, finalization_kind: str = 'workspace'
) -> None:
    """Add the same content-free deadline reminder to every evaluated CLI."""

    if finalization_kind not in {'workspace', 'response'}:
        raise ValueError('Unknown finalization contract.')
    if not status or not status.get("final_phase"):
        return
    used = int(status["used"])
    limit = int(status["limit"])
    remaining = int(status["remaining"])
    if finalization_kind == 'response':
        reminder = (
            f"Evaluation model-request budget: request {used}/{limit}; {remaining} remain afterward. "
            "Stop broad exploration and prioritize the original submission action when available. "
            "Return your best grounded answer or action in the originally required format. "
            "Do not invent new tools or claim actions or validation that were not executed."
        )
        if remaining == 0:
            reminder += ' This is the final available model response.'
    elif remaining == 0:
        reminder = (
            f"FINAL evaluation model request {used}/{limit}. No later model response is available. "
            "Do not inspect, explain, or defer work. Use the available editing tool now to create or repair the "
            "deliverable. If edits already exist, make only the most necessary final correction. The harness will "
            "run one fixed validation/materialization command after this response when needed."
        )
    else:
        reminder = (
            f"Evaluation step budget: model request {used}/{limit}; {remaining} requests remain after this response. "
            "Stop broad exploration. Edit the deliverable now, validate once if possible, and finalize using the best "
            "current workspace state before the budget ends."
        )
    messages = payload.get("messages")
    if isinstance(messages, list):
        messages.append({"role": "user", "content": reminder})
