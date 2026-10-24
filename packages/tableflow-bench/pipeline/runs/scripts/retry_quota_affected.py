"""retry-quota-affected: re-run the tasks hit by the v4 gateway-quota window
and chain timeouts, under the CURRENT (unchanged) v4 mechanisms.

- task_279, task_285: 1800s chain timeouts in main-v4.
- task_300: recorded as timeout in main-v4 (video task).
- task_398: quota-hit during repair round (combo target, never finished clean).
- task_43: quota-killed main session (v3 passed it) — representative re-run.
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
RUN = ROOT / "runs" / "retry-quota-affected"
(RUN / "ours" / "records").mkdir(parents=True, exist_ok=True)

TASKS = ["task_279", "task_285", "task_300", "task_398", "task_43"]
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
