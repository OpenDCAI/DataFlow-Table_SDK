"""Typed, dataset-agnostic records used by the BIRD-INTERACT harness."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Literal


BirdMode = Literal["a-interact", "c-interact"]

CONTROLLED_TASK_FIELDS = {
    "clean_up_sqls",
    "conditions",
    "difficulty_tier",
    "external_knowledge",
    "sol_sql",
    "test_cases",
    "oracle_knowledge",
    "ground_truth",
    "gold_sql",
    "knowledge_ambiguity",
    "preprocess_sql",
    "query",
    "user_query_ambiguity",
}


def _public_task_value(value: Any) -> Any:
    """Recursively remove scorer, simulator, and benchmark-control fields."""
    if isinstance(value, dict):
        return {
            key: _public_task_value(item)
            for key, item in value.items()
            if str(key).lower() not in CONTROLLED_TASK_FIELDS
        }
    if isinstance(value, list):
        return [_public_task_value(item) for item in value]
    return value


@dataclass(frozen=True)
class BirdTask:
    """The public fields required to sample and dispatch one BIRD task."""

    instance_id: str
    selected_database: str
    amb_user_query: str
    has_follow_up: bool
    raw: dict[str, Any] = field(repr=False, compare=False)

    @classmethod
    def from_mapping(cls, payload: dict[str, Any]) -> "BirdTask":
        instance_id = str(payload.get("instance_id") or "").strip()
        database = str(payload.get("selected_database") or "").strip()
        query = str(payload.get("amb_user_query") or "").strip()
        if not instance_id or not database or not query:
            raise ValueError(
                "BIRD task requires instance_id, selected_database, and amb_user_query."
            )
        follow_up = payload.get("follow_up") or {}
        return cls(
            instance_id=instance_id,
            selected_database=database,
            amb_user_query=query,
            has_follow_up=bool(follow_up.get("query")),
            raw=payload,
        )

    def for_agent(self) -> "BirdTask":
        """Return the public task view; controlled scorer fields stay private."""
        public = _public_task_value(self.raw)
        return BirdTask(
            instance_id=self.instance_id,
            selected_database=self.selected_database,
            amb_user_query=self.amb_user_query,
            has_follow_up=self.has_follow_up,
            raw=public,
        )


@dataclass(frozen=True)
class SampleManifest:
    """A deterministic, data-free selection of BIRD task identifiers."""

    benchmark: str
    mode: BirdMode
    seed: int
    requested_count: int
    dataset_sha256: str
    task_ids: list[str]
    strata: dict[str, int]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class RunPricing:
    """Provider pricing in USD per one million tokens."""

    input_per_million: float
    output_per_million: float
    cached_input_per_million: float = 0.0

    def estimate_cost(
        self,
        *,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cached_input_tokens: int = 0,
    ) -> float:
        return (
            input_tokens * self.input_per_million
            + output_tokens * self.output_per_million
            + cached_input_tokens * self.cached_input_per_million
        ) / 1_000_000


@dataclass
class BirdRunRecord:
    """One completed or failed task evaluation, serialized as JSONL."""

    backend: str
    mode: BirdMode
    task_id: str
    database: str
    elapsed_seconds: float
    phase1_passed: bool = False
    phase2_passed: bool = False
    total_reward: float = 0.0
    interaction_count: int = 0
    bird_coins_used: float | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cached_input_tokens: int = 0
    error_class: str | None = None
    error: str | None = None
    actions: list[dict[str, Any]] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
