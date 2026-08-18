from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Literal


RunStatus = Literal["completed", "agent_failure", "infra_failure"]


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens


@dataclass
class AdapterResult:
    status: RunStatus
    latency_sec: float
    output_path: str | None = None
    usage: Usage = field(default_factory=Usage)
    error: str | None = None
    retryable: bool = False
    exit_code: int | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class RunRecord:
    schema_version: str
    backend: str
    model: str
    task_uid: str
    category: str
    source_id: str
    attempt: int
    status: RunStatus
    retryable: bool
    latency_sec: float
    output_path: str | None
    usage: Usage
    error: str | None
    exit_code: int | None
    started_at: str
    finished_at: str
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
