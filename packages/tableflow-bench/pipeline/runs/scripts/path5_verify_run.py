"""path5-verify: module-first routing flip + display-scoped fixes.

Targets: the 5 multi-stage failures from main-v3 (23/123/159/168/398 — all
display-scoped video/doc questions) and the 3 v2-passed tasks lost in v3
(18/128/361). Controls: 6 single-extraction passes (43/85/199/267/312/391)
and 3 bash-only passes (10/44/86) — the bash controls are the critical test
of the routing flip: they must not regress now that data work is pushed to
run_extraction/run_processing.
"""
import os
import sys
import json
from pathlib import Path

os.environ["DS_ANSWER_CONTRACT"] = "1"
os.environ["DS_SELF_CHECK"] = "1"
sys.path.insert(0, "/Users/kellan/Project/DataFlow-Table_SDK/packages/tableflow-bench/pipeline")

from dataspace_pipeline.task_sampling import discover_tasks
from dataspace_pipeline.runner import run_system
from dataspace_pipeline.harness.tableflow_harness import TableFlowHarness

ROOT = Path("/Users/kellan/Project/DataFlow-Table_SDK/packages/tableflow-bench/pipeline")
RUN = ROOT / "runs" / "path5-verify"
(RUN / "ours" / "records").mkdir(parents=True, exist_ok=True)

TASKS = [
    "task_23", "task_123", "task_159", "task_168", "task_398",
    "task_18", "task_128", "task_361",
    "task_43", "task_85", "task_199", "task_267", "task_312", "task_391",
    "task_10", "task_44", "task_86",
]
(RUN / "task_list.json").write_text(json.dumps(TASKS))

wanted = set(TASKS)
all_tasks = discover_tasks(ROOT / "data" / "DataSpace-Benchmark")
tasks = [t for t in all_tasks if t.task_id in wanted]
assert len(tasks) == len(wanted), f"missing: {wanted - {t.task_id for t in tasks}}"

harness = TableFlowHarness()
results = run_system(harness, tasks, RUN, concurrency=2)
ok = sum(1 for r in results if r.ok)
print(f"\nDONE: {ok}/{len(results)} harness-ok")
for r in results:
    print(f"  {r.task_id}: ok={r.ok} time={r.productive_time_sec:.0f}s {(r.error or '')[:60]}")
