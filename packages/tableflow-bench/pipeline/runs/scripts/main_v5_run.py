"""Full 60-task evaluation run (main-v5): all mechanisms on.

Launched by loop_monitor.py when the small verify improves. Concurrency 2,
DS_ANSWER_CONTRACT=1. Breakpoint-resume by records existence.
"""
import os
import sys
import json
from pathlib import Path

os.environ["DS_ANSWER_CONTRACT"] = "1"
sys.path.insert(0, "/Users/kellan/Project/DataFlow-Table_SDK/packages/tableflow-bench/pipeline")

from dataspace_pipeline.task_sampling import discover_tasks
from dataspace_pipeline.runner import run_system
from dataspace_pipeline.harness.tableflow_harness import TableFlowHarness

ROOT = Path("/Users/kellan/Project/DataFlow-Table_SDK/packages/tableflow-bench/pipeline")
RUN = ROOT / "runs" / "main-v5"
RUN.mkdir(parents=True, exist_ok=True)
(RUN / "ours" / "records").mkdir(parents=True, exist_ok=True)

gold = {d.name for d in (ROOT / "data/DataSpace-Benchmark/output").iterdir()
        if (d / "gold.csv").is_file()}
all_tasks = discover_tasks(ROOT / "data/DataSpace-Benchmark")
tasks = [t for t in all_tasks if t.task_id in gold]
print(f"60-task full run: {len(tasks)} scorable tasks")

harness = TableFlowHarness()
results = run_system(harness, tasks, RUN, concurrency=2)

ok = sum(1 for r in results if r.ok)
print(f"\nFULL RUN DONE: {ok}/{len(results)} ok")
