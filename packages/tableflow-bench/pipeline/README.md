# DataSpace × TableFlow benchmark pipeline

Evaluate **TableFlow (ours)** against **Claude Code** and **Codex** baselines on the
[DataSpace](https://github.com/HKUSTDial/DataSpace) benchmark (KDD Cup 2026 Data
Agent Track).

## What it does

- Runs the three systems headless on sampled DataSpace tasks (default: 100).
- Uses one shared backbone (`claude-sonnet-5` via the zcloud gateway) for all
  three systems so the comparison isolates the harness/framework.
- Records per-task: Task Accuracy (official evaluator), wall-clock time
  **excluding API-retry overhead**, and API cost at Sonnet list prices.
- Retries infrastructure failures (API/network) automatically; a task is only
  finalized as correct/incorrect by its own merit, never by an API outage.
- Watches runs continuously (monitor loop) and surfaces anomalies early.

## Layout

```
packages/tableflow-bench/pipeline/
├── README.md
├── pyproject.toml
├── dataspace_evaluation/    # official evaluator (vendored, unmodified)
├── dataspace_pipeline/
│   ├── __init__.py
│   ├── config.py            # gateway/model/prices/limits
│   ├── task_sampling.py     # sample N tasks incl. all 60 public-reference ones
│   ├── harness/
│   │   ├── __init__.py
│   │   ├── base.py          # HarnessResult, retry policy, timing rules
│   │   ├── tableflow_harness.py   # ours: DataFlowSystem (router → stages)
│   │   ├── claude_code.py         # claude -p headless with sandboxing
│   │   └── codex.py               # codex exec headless with sandboxing
│   ├── metrics.py           # token→cost at Sonnet prices, timing rollups
│   ├── runner.py            # batch orchestration, resume, per-task records
│   └── monitor.py           # periodic health checks of an active batch
├── run_eval.py              # CLI entrypoint
└── data/                    # benchmark archive + extracted workspace (gitignored)
```

## Quick start

```bash
# 1. download + extract benchmark into data/
# 2. smoke test one task on all three systems
python run_eval.py smoke --benchmark-root data/DataSpace-Benchmark

# 3. full run
python run_eval.py run --systems ours,claude-code,codex --num-tasks 100
python run_eval.py report --run-root runs/<run_id>
```
