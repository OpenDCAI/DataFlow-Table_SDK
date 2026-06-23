"""DataFlowSystem — the unified entry point.

Single task:
    system = DataFlowSystem()
    result = system.run("Analyze the trends in this folder", {"data_folder": "./data"})

Batch (parallel):
    results = asyncio.run(system.run_batch([
        {"task": "...", "inputs": {...}},
        {"task": "...", "inputs": {...}},
    ], max_concurrency=4))
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from .orchestrator import run_router
from .registry import StageRegistry, default_registry


class DataFlowSystem:
    """Natural-language entry that routes a task across registered stages."""

    def __init__(
        self,
        registry: StageRegistry | None = None,
        model_name: str = "claude-sonnet-4-6",
        work_dir: str | Path = "./dataflow_runs",
        permission_mode: str = "bypassPermissions",
        max_turns: int = 20,
    ) -> None:
        self.registry = registry or default_registry()
        self.model_name = model_name
        self.work_dir = Path(work_dir)
        self.permission_mode = permission_mode
        self.max_turns = max_turns

    def _new_context(self) -> dict[str, Any]:
        return {
            "work_dir": str(self.work_dir),
            "model_name": self.model_name,
            "results": {},
        }

    async def run_async(self, task: str, inputs: dict[str, Any] | None = None) -> dict[str, Any]:
        """Route one task. The router agent decides which stages to invoke."""
        context = self._new_context()
        return await run_router(
            task,
            inputs or {},
            self.registry,
            context,
            model_name=self.model_name,
            permission_mode=self.permission_mode,
            max_turns=self.max_turns,
        )

    def run(self, task: str, inputs: dict[str, Any] | None = None) -> dict[str, Any]:
        """Synchronous wrapper around run_async."""
        try:
            return asyncio.run(self.run_async(task, inputs))
        except RuntimeError as exc:
            if "asyncio.run() cannot be called" not in str(exc):
                raise
            loop = asyncio.new_event_loop()
            try:
                return loop.run_until_complete(self.run_async(task, inputs))
            finally:
                loop.close()

    async def run_batch(
        self,
        tasks: list[dict[str, Any]],
        max_concurrency: int = 4,
    ) -> list[dict[str, Any]]:
        """Run many independent tasks concurrently.

        Each task is a dict: {"task": str, "inputs": dict}. A Semaphore caps
        concurrent router agents to avoid provider rate limits. A failing task
        yields an error dict rather than aborting the whole batch.
        """
        sem = asyncio.Semaphore(max_concurrency)

        async def _one(item: dict[str, Any]) -> dict[str, Any]:
            async with sem:
                return await self.run_async(item["task"], item.get("inputs"))

        results = await asyncio.gather(
            *[_one(t) for t in tasks], return_exceptions=True
        )
        normalized: list[dict[str, Any]] = []
        for item, res in zip(tasks, results):
            if isinstance(res, BaseException):
                normalized.append({"task": item.get("task"), "error": str(res)})
            else:
                normalized.append(res)
        return normalized
