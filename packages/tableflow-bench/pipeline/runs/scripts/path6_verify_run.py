"""path6-verify: round-8 mechanisms (auditor self-check + coverage warning).

Targets — the semantic regressions the module-first flip caused:
- task_337 / task_196: correct chain answers OVERWRITTEN by the self-check's
  own sloppy re-parse (auditor-role fix must keep the chain answer).
- task_33 / task_371: extraction pulled a wrong universe (989/12962; 1547-row
  divergence) — coverage warning must let the router catch it.
- task_402: wrong source file picked by extraction.
Controls (must not regress):
- task_10 (combo pass), task_43 (retry pass), task_85 / task_199 (extraction
  passes), task_259 (v4 combo pass).
"""
import os
import sys
import json
from pathlib import Path

os.environ["DS_ANSWER_CONTRACT"] = "1"
os.environ["DS_SELF_CHECK"] = "1"
os.environ["DS_GATEWAY_MODE"] = os.environ.get("DS_GATEWAY_MODE", "openai")
sys.path.insert(0, "/Users/kellan/Project/DataFlow-Table_SDK/packages/tableflow-bench/pipeline")

from dataspace_pipeline.task_sampling import discover_tasks
from dataspace_pipeline.runner import run_system
from dataspace_pipeline.harness.tableflow_harness import TableFlowHarness

ROOT = Path("/Users/kellan/Project/DataFlow-Table_SDK/packages/tableflow-bench/pipeline")
RUN = ROOT / "runs" / "path6-verify"
(RUN / "ours" / "records").mkdir(parents=True, exist_ok=True)

TASKS = [
    "task_337", "task_196", "task_33", "task_371", "task_402",
    "task_10", "task_43", "task_85", "task_199", "task_259",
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
