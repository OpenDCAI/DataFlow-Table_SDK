"""path3-verify: small verify batch for the precision-discipline + self-check round.

Targets: the 8 semantic failures from path2-verify findings: enforced-code self-check, softened ±1 column handling, contract-authority note
159/168/182/257 junk-guard survivors with wrong rows). Controls: task_10/103
(passed path1) and task_44/86 (passed v2, first rerun under the new prompts).
Gate: controls must all pass AND targets must net-improve before the 60-task run.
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
RUN = ROOT / "runs" / "path3-verify"
(RUN / "ours" / "records").mkdir(parents=True, exist_ok=True)

TASKS = [
    "task_18", "task_102", "task_111", "task_129",
    "task_159", "task_168", "task_182", "task_257",
    "task_10", "task_103", "task_44", "task_86",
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
