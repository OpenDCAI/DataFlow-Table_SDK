"""Model-owned candidate lifecycle policy used by the offline experiment."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping


@dataclass(frozen=True)
class CandidatePolicy:
    max_executions: int = 3
    model_submission_first: bool = True
    automatic_selection: bool = False

    def can_execute(self, execution_count: int) -> bool:
        return isinstance(execution_count, int) and execution_count < self.max_executions

    def can_submit(self, candidate_id: str, known_candidates: Mapping[str, Any]) -> bool:
        return bool(candidate_id and candidate_id in known_candidates)


DEFAULT_CANDIDATE_POLICY = CandidatePolicy()

