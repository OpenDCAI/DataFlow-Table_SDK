"""Small client for the official BIRD-Interact ADK services."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any
from urllib.request import Request, urlopen


@dataclass(frozen=True)
class BirdServiceUrls:
    database: str = "http://localhost:6002"
    user_simulator: str = "http://localhost:6001"


class BirdServiceClient:
    """Routes all task state changes through the official evaluator services."""

    def __init__(self, urls: BirdServiceUrls = BirdServiceUrls()) -> None:
        self.urls = urls

    @staticmethod
    def _post(base_url: str, path: str, payload: dict[str, Any], timeout: float = 120.0) -> dict[str, Any]:
        body = json.dumps(payload).encode("utf-8")
        request = Request(
            base_url.rstrip("/") + path,
            data=body,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            method="POST",
        )
        with urlopen(request, timeout=timeout) as response:  # nosec B310 - explicit local evaluator URL
            parsed = json.loads(response.read().decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError(f"Unexpected BIRD response from {path}: {type(parsed).__name__}")
        return parsed

    def initialize(self, *, task_id: str, task_data: dict[str, Any], mode: str) -> None:
        payload = {"task_id": task_id, "task_data": {**task_data, "_interact_mode": mode}}
        self._post(self.urls.database, "/init_task", payload)
        self._post(self.urls.user_simulator, "/init_task", payload)

    def cleanup(self, task_id: str) -> None:
        self._post(self.urls.database, "/cleanup_task", {"task_id": task_id}, timeout=30.0)

    def schema(self, task_id: str) -> str:
        return str(self._post(self.urls.database, "/schema", {"task_id": task_id}).get("schema") or "")

    def column_meanings(self, task_id: str) -> str:
        return str(self._post(self.urls.database, "/all_column_meanings", {"task_id": task_id}).get("column_meanings") or "")

    def column_meaning(self, task_id: str, table_name: str, column_name: str) -> str:
        return str(self._post(self.urls.database, "/column_meaning", {"task_id": task_id, "table_name": table_name, "column_name": column_name}).get("meaning") or "")

    def knowledge_names(self, task_id: str) -> list[str]:
        result = self._post(self.urls.database, "/knowledge_names", {"task_id": task_id}).get("names") or []
        return [str(item) for item in result]

    def knowledge(self, task_id: str, name: str | None = None) -> str:
        return str(self._post(self.urls.database, "/knowledge", {"task_id": task_id, "knowledge_name": name}).get("knowledge") or "")

    def ask_user(self, task_id: str, question: str, *, timeout: float = 120.0) -> str:
        return str(
            self._post(
                self.urls.user_simulator,
                "/ask",
                {"task_id": task_id, "question": question},
                timeout=timeout,
            ).get("answer")
            or ""
        )

    def execute(self, task_id: str, sql: str) -> dict[str, Any]:
        return self._post(self.urls.database, "/execute", {"task_id": task_id, "sql": sql})

    def submit(self, task_id: str, sql: str) -> dict[str, Any]:
        return self._post(self.urls.database, "/submit", {"task_id": task_id, "sql": sql})

    def phase_transition(self, task_id: str) -> None:
        self._post(self.urls.user_simulator, "/phase_transition", {"task_id": task_id})
