"""Tests for batch parallelism in DataFlowSystem.run_batch."""

from __future__ import annotations

import asyncio

from tableflow.system.system import DataFlowSystem


def test_run_batch_concurrency_and_isolation():
    system = DataFlowSystem()

    active = {"now": 0, "max": 0}

    async def fake_run_async(task, inputs=None):
        active["now"] += 1
        active["max"] = max(active["max"], active["now"])
        await asyncio.sleep(0.02)
        active["now"] -= 1
        if inputs and inputs.get("boom"):
            raise RuntimeError("intentional failure")
        return {"task": task, "ok": True}

    system.run_async = fake_run_async

    tasks = [{"task": f"t{i}", "inputs": {}} for i in range(8)]
    tasks.append({"task": "tfail", "inputs": {"boom": True}})

    results = asyncio.run(system.run_batch(tasks, max_concurrency=3))

    assert active["max"] <= 3
    assert len(results) == 9

    fail = next(r for r in results if r.get("task") == "tfail")
    assert "error" in fail and "intentional failure" in fail["error"]

    ok = [r for r in results if r.get("ok")]
    assert len(ok) == 8
