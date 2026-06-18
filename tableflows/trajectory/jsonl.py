from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from tableflows.contracts import TrajectoryEvent


class JSONLTrajectoryWriter:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def append(self, event: TrajectoryEvent | dict[str, Any]) -> None:
        if isinstance(event, TrajectoryEvent):
            payload = event.model_dump(mode="json")
        else:
            payload = event
        with self.path.open("a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")

