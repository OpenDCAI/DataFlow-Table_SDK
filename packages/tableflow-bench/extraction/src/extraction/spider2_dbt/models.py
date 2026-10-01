"""Public task records for Spider 2.0 DBT."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Spider2DbtTask:
    """A task view that is safe to provide to an evaluated agent."""

    instance_id: str
    instruction: str
    task_type: str

    @classmethod
    def from_mapping(cls, payload: dict[str, Any]) -> "Spider2DbtTask":
        instance_id = str(payload.get("instance_id") or "").strip()
        instruction = str(payload.get("instruction") or "").strip()
        task_type = str(payload.get("type") or "").strip()
        if not instance_id or not instruction:
            raise ValueError("Spider2-DBT tasks require instance_id and instruction.")
        if task_type and task_type.upper() != "DBT":
            raise ValueError(f"Unsupported Spider2-DBT task type: {task_type!r}.")
        return cls(instance_id=instance_id, instruction=instruction, task_type=task_type or "DBT")
