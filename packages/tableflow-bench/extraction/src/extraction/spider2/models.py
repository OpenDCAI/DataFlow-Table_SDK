"""Public, data-free Spider 2.0-Lite task records."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Literal


SpiderDialect = Literal["bigquery", "sqlite", "snowflake"]


def dialect_for_instance(instance_id: str) -> SpiderDialect:
    """Derive the SQL dialect from the public Spider 2.0-Lite identifier."""

    normalized = str(instance_id or "").lower()
    if normalized.startswith(("bq", "ga")):
        return "bigquery"
    if normalized.startswith("local"):
        return "sqlite"
    if normalized.startswith("sf"):
        return "snowflake"
    raise ValueError(f"Cannot determine Spider 2.0-Lite dialect for {instance_id!r}.")


@dataclass(frozen=True)
class SpiderTask:
    """Only the public task fields supplied by Spider 2.0-Lite."""

    instance_id: str
    database: str
    question: str
    external_knowledge: str

    @classmethod
    def from_mapping(cls, payload: dict[str, Any]) -> "SpiderTask":
        instance_id = str(payload.get("instance_id") or "").strip()
        database = str(payload.get("db") or "").strip()
        question = str(payload.get("question") or "").strip()
        knowledge = str(payload.get("external_knowledge") or "").strip()
        if not instance_id or not database or not question:
            raise ValueError("Spider task requires instance_id, db, and question.")
        return cls(
            instance_id=instance_id,
            database=database,
            question=question,
            external_knowledge=knowledge,
        )

    @property
    def dialect(self) -> SpiderDialect:
        return dialect_for_instance(self.instance_id)


@dataclass(frozen=True)
class SpiderManifest:
    """A deterministic, data-free Spider selection used by all backends."""

    benchmark: str
    seed: int
    requested_count: int
    dataset_sha256: str
    task_ids: list[str]
    strata: dict[str, int]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

