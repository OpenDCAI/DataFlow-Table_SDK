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
from typing import Any, Callable

from .orchestrator import run_router
from .registry import StageRegistry, default_registry
from tableflow.core.config import get_model
from tableflow.core.logging_setup import setup_logging

logger = logging.getLogger(__name__)


class DataFlowSystem:
    """Natural-language entry that routes a task across registered stages."""

    def __init__(
        self,
        registry: StageRegistry | None = None,
        model_name: str | None = None,
        work_dir: str | Path = "./dataflow_runs",
        permission_mode: str = "bypassPermissions",
        max_turns: int = 20,
        router_model: str | None = None,
    ) -> None:
        setup_logging()
        self.registry = registry or default_registry()
        # All stages share one unified model, resolved from DF_MODEL (or legacy
        # per-stage env vars) via get_model(). The router can optionally use a
        # cheaper/faster model via DF_ROUTER_MODEL, but defaults to the same.
        self.model_name = model_name or get_model()
        self.router_model = (
            router_model
            or os.getenv("DF_ROUTER_MODEL")
            or self.model_name
        )
        self.work_dir = Path(work_dir)
        self.permission_mode = permission_mode
        self.max_turns = max_turns

    def _new_context(
        self,
        task: str = "",
        progress_callback: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        context = {
            "work_dir": str(self.work_dir),
            "model_name": self.model_name,
            "task": task,
            "results": {},
        }
        if progress_callback is not None:
            context["progress_callback"] = progress_callback
        return context

    async def run_async(
        self,
        task: str,
        inputs: dict[str, Any] | None = None,
        *,
        deep_thinking: bool = False,
        progress_callback: Callable[[dict[str, Any]], None] | None = None,
        resume_session_id: str = "",
    ) -> dict[str, Any]:
        """Route one task. The router agent decides which stages to invoke.

        Passing resume_session_id continues that prior conversation, so the
        agent sees its earlier exploration instead of re-solving from scratch
        (used by the answer-contract repair round).
        """
        logger.info("router start: task=%r, deep_thinking=%s", (task or "")[:120], deep_thinking)
        context = self._new_context(task, progress_callback)
        result = await run_router(
            task,
            inputs or {},
            self.registry,
            context,
            model_name=self.router_model,
            permission_mode=self.permission_mode,
            max_turns=self.max_turns,
            deep_thinking=deep_thinking,
            resume_session_id=resume_session_id,
        )
        called = [c.get("name") for c in (result.get("tool_calls") or [])]
        stage_calls = [
            name for name in called if isinstance(name, str) and "run_" in name
        ]
        analysis_result = (context.get("results") or {}).get("analysis") or {}
        if (
            stage_calls
            and str(stage_calls[-1]).endswith("run_analysis")
            and analysis_result.get("answer")
            and not result.get("error")
        ):
            # The analysis stage already produced the contractually formatted,
            # evidence-aware user answer. Preserve it verbatim instead of
            # letting the thin router turn it back into a generic summary.
            result["router_final_text"] = result.get("final_text", "")
            result["final_text"] = analysis_result["answer"]
            result["summary"] = analysis_result.get("summary") or analysis_result["answer"]
        else:
            result.setdefault("summary", result.get("final_text", ""))
        # Attach the delivery verification report for the newest tabular
        # artifact, if any: the system verifies its own products so callers
        # (product API, eval harness) get a structured quality verdict with
        # the result instead of having to re-implement one outside.
        try:
            from .artifacts import latest as _latest_artifact
            from .verification import delivery_report as _delivery_report

            _art = _latest_artifact(context, kind="table")
            if _art is not None:
                _src_rows = (_art.provenance or {}).get("source_row_count")
                result["delivery_verification"] = _delivery_report(
                    _art.path, source_row_count=_src_rows
                )
        except Exception as exc:  # verification must never break a run
            logger.debug("delivery verification skipped: %s", exc)
        logger.info(
            "router done: stages_called=%s, error=%s",
            called or "none",
            (result.get("error") or "")[:120] or None,
        )
        return result

    def run(
        self,
        task: str,
        inputs: dict[str, Any] | None = None,
        *,
        resume_session_id: str = "",
    ) -> dict[str, Any]:
        """Synchronous wrapper around run_async."""
        try:
            return asyncio.run(self.run_async(task, inputs, resume_session_id=resume_session_id))
        except RuntimeError as exc:
            if "asyncio.run() cannot be called" not in str(exc):
                raise
            loop = asyncio.new_event_loop()
            try:
                return loop.run_until_complete(
                    self.run_async(task, inputs, resume_session_id=resume_session_id)
                )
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
