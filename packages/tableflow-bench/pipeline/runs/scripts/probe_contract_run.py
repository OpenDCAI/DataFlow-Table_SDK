"""Contract probe: tasks 128/200/371 validate the entity-representation rules.

After main-v5, prompts.py gained the canonical-short-name entity rule and the
contract extractor gained matching rules. These three tasks failed in v3+v5
on exactly that pattern (gold uses abbreviated entity names; v5 delivered
full legal names plus extra columns).

Launch with DS_BENCHMARK_ROOT pointing at the unpacked DataSpace-Benchmark.
Breakpoint-resume by records existence.
"""
import os
import sys
from pathlib import Path

os.environ["DS_ANSWER_CONTRACT"] = "1"
os.environ["DS_GATEWAY_MODE"] = "openai"
sys.path.insert(0, "/Users/kellan/Project/DataFlow-Table_SDK/packages/tableflow-bench/pipeline")

from dataspace_pipeline.task_sampling import discover_tasks
from dataspace_pipeline.runner import run_system
from dataspace_pipeline.harness.tableflow_harness import TableFlowHarness

ROOT = Path("/Users/kellan/Project/DataFlow-Table_SDK/packages/tableflow-bench/pipeline")
BENCH_ROOT = Path(
    os.environ.get("DS_BENCHMARK_ROOT", str(ROOT / "data" / "DataSpace-Benchmark"))
)
RUN = ROOT / "runs" / "probe-contract"
RUN.mkdir(parents=True, exist_ok=True)
(RUN / "ours" / "records").mkdir(parents=True, exist_ok=True)

PROBE_TASKS = {"task_128", "task_200", "task_371"}

all_tasks = discover_tasks(BENCH_ROOT)
tasks = [t for t in all_tasks if t.task_id in PROBE_TASKS]
missing = PROBE_TASKS - {t.task_id for t in tasks}
if missing:
    sys.exit(f"probe tasks not found in benchmark root {BENCH_ROOT}: {sorted(missing)}")
print(f"contract probe tasks: {[t.task_id for t in tasks]}")

harness = TableFlowHarness()
results = run_system(harness, tasks, RUN, concurrency=1)

ok = sum(1 for r in results if r.ok)
print(f"\nPROBE DONE: {ok}/{len(results)} ok")
for r in results:
    print(f"  {r.task_id}: {'PASS' if r.ok else 'FAIL'}")
