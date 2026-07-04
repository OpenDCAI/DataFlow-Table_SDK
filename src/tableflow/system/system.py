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
import logging
import os
from pathlib import Path
from typing import Any

from .orchestrator import run_router
from .registry import StageRegistry, default_registry
from tableflow.core.logging_setup import setup_logging

logger = logging.getLogger(__name__)


class DataFlowSystem:
    """Natural-language entry that routes a task across registered stages."""

    def __init__(
        self,
        registry: StageRegistry | None = None,
        model_name: str = "claude-sonnet-4-6",
        work_dir: str | Path = "./dataflow_runs",
        permission_mode: str = "bypassPermissions",
        max_turns: int = 20,
        router_model: str | None = None,
    ) -> None:
        setup_logging()
        self.registry = registry or default_registry()
        # Stages do the real work with the capable model; the router only picks
        # which stage(s) to run, so it can use a faster/cheaper model. Defaults
        # to a Haiku router unless explicitly overridden (env DF_ROUTER_MODEL).
        self.model_name = model_name
        self.router_model = (
            router_model
            or os.getenv("DF_ROUTER_MODEL")
            or "claude-haiku-4-5-20251001"
        )
        self.work_dir = Path(work_dir)
        self.permission_mode = permission_mode
        self.max_turns = max_turns

    def _new_context(self) -> dict[str, Any]:
        return {
            "work_dir": str(self.work_dir),
            "model_name": self.model_name,
            "results": {},
        }

    async def run_async(self, task: str, inputs: dict[str, Any] | None = None, *, deep_thinking: bool = False) -> dict[str, Any]:
        """Route one task. The router agent decides which stages to invoke."""
        logger.info("router start: task=%r, deep_thinking=%s", (task or "")[:120], deep_thinking)
        context = self._new_context()
        result = await run_router(
            task,
            inputs or {},
            self.registry,
            context,
            model_name=self.router_model,
            permission_mode=self.permission_mode,
            max_turns=self.max_turns,
            deep_thinking=deep_thinking,
        )
        called = [c.get("name") for c in (result.get("tool_calls") or [])]
        logger.info(
            "router done: stages_called=%s, error=%s",
            called or "none",
            (result.get("error") or "")[:120] or None,
        )
        return result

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
