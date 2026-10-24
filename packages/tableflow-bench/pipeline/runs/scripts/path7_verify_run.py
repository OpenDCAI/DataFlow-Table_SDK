"""path7-verify: THREE-LAYER system architecture validation batch.

New mechanisms under test (all landed since path6 launched):
  L1 composability — PLAN FIRST protocol (explicit decomposition, executor
     assignment by module strength, revocable via REVISED PLAN).
  L2 typed artifacts — schema + provenance + verification verdict registry.
  L3 boundary verification — publish-time deterministic checks (junk cells,
     ragged rows, coverage vs source, NULL fraction) surfaced as
     VERIFIED/SUSPECT in stage summaries; delivery verification attached to
     the system result.

Targets (measured failure archetypes the layers target):
  - task_33 / task_371: wrong-universe extraction (coverage verdict must fire)
  - task_337 / task_196: chain-correct answers corrupted post-hoc (auditor
    self-check already fixed the tampering; plan+verdicts should keep chains
    honest end to end)
  - task_402: wrong source selection (provenance + source-fidelity discipline)
  - task_23 / task_398: display-scoped chains that succeeded in path5 retry
    conditions (composition wins to keep)
Controls (routing/archetype diversity, must not regress):
  - bash-archetype passes: task_10(task_44-replacement: combo pass), task_85,
    task_264
  - extraction passes: task_199, task_391
  - combo pass: task_269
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
RUN = ROOT / "runs" / "path7-verify"
(RUN / "ours" / "records").mkdir(parents=True, exist_ok=True)

TASKS = [
    "task_33", "task_371", "task_337", "task_196", "task_402",
    "task_23", "task_398",
    "task_10", "task_85", "task_264", "task_199", "task_391", "task_269",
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
