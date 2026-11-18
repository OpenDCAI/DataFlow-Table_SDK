# tableflow-bench

Benchmark, offline-scoring, and regression tooling for the `tableflow` product
SDK. This package depends on `dataflow-table-sdk` (`tableflow`) and is where
everything needed to score a route against a dataset or replay a full
pipeline belongs — none of which a product deployment needs to install.

## Module Evaluation

For the DataSpace full-pipeline evaluation (unified system + external baselines
+ system-layer ablations), see [pipeline/README.md](pipeline/README.md).

The analysis and visualization runners are independent of the full pipeline.
Benchmark payloads stay in the ignored `data/` folders and resumable JSONL
records and summaries are written under `runs/`.

```bash
export TABLE_API_URL="https://gateway.example"
export TABLE_API_KEY="..."

python packages/tableflow-bench/scripts/run_matrix.py \
  --skip-download \
  --output-root runs/formal-20260829 \
  --task-concurrency 4 \
  --max-jobs 3
```

The launcher runs 36 resumable jobs: three agents, three models, and four
benchmarks. DABench uses all 257 tasks; T2RBench, VisEval, and PLOTCRAFT each
use a deterministic 300-task sample. Every task is run three valid times; API
failures are recorded and retried without counting toward the three. See
`PROTOCOL.md` for sampling, metrics, headless permissions, and accounting.

`our` calls public module entry points. `claude` and `codex` invoke the current
headless CLIs. Each result records task/trial/model identity, prompt hash,
latency, normalized token usage, comparable cost, failure type, scores, and
artifact paths. `scripts/make_report.py` emits a Feishu-ready report with each
metric's three-round mean and max-minus-min range. `TABLE_PRICE_JSON` can
override the rate card. Credentials are never written to disk.

Use `scripts/download_benchmarks.py --all` for DABench, T2RBench, and VisEval.
PLOTCRAFT task files come from the pinned official release; then run
`scripts/download_plotcraft_data.py --data-root <official-data-dir>` to fetch
the reproducible size-bounded input subset. Dataset and `runs/` paths are
ignored by Git.

## Design Rationale

The product SDK (`tableflow`) and this package share the same core logic —
routes, agents, tools — and differ only in what they're called for. A
benchmark run needs a fixed dataset layout, an offline scorer that reads gold
answers, cost/latency aggregation across many runs, and ablation flags to
compare tool policies. None of that belongs in a package a product deployment
installs, and none of it should fork the actual route logic — a bench runner
should always drive the same `ExtractionEntry` / `ProcessingClaudeSDKEntry` /
`InsightEntry` / `DataFlowSystem` the product uses, not a second copy.

This is why the split is a separate *distribution*, not a separate
*implementation*: every bench runner here should import the route's public
entry point from `tableflow` and only add the dataset-specific and scoring
code around it. If a route's core logic changes, both the product and the
bench results reflect that change automatically — there is no second copy to
keep in sync.

## Package Layout

One directory per product route, each laid out the same way:

```text
tableflow-bench/
  extraction/
    data/       external dataset placeholder (e.g. HDR-Bench), gitignored except README
    src/extraction/    tableflow_bench.extraction — bench runners, cost/latency reports
    tests/
  processing/
    data/       external dataset placeholder (e.g. RITBench, SpreadsheetBench)
    src/processing/     tableflow_bench.processing — baselines, offline scorers
    tests/
  analysis/
    data/       external dataset placeholder (e.g. DataCrossBench)
    src/analysis/       tableflow_bench.analysis — batch runner, cost report
    tests/
  visualization/
    data/
    src/visualization/  tableflow_bench.visualization
    tests/
  pipeline/
    data/       placeholder only; pipeline cases reference each route's own data/
    src/pipeline/       tableflow_bench.pipeline — full extraction -> processing
                         -> analysis -> visualization end-to-end runner
    tests/
```

Each module's code lives under `<module>/src/<module>/` (the standard `src/`
layout — the outer `<module>/` is the directory a human browses to find
everything related to that route; the inner `src/<module>/` is the actual
importable Python package). `tableflow_bench` itself is a native namespace
package (no `tableflow_bench/__init__.py`) so each route's code can live in
its own top-level directory while still being importable as
`tableflow_bench.<module>`.

`pipeline/` is the one module that doesn't map to a single product route — it
drives the router (`DataFlowSystem`) across a full chain of stages, so its
`data/` directory stays a placeholder; per-route benchmark data lives under
each route's own `data/`.

The Processing suite includes generation, baseline adapters, official scoring,
reports and tests for SB2 and SheetCopilot, plus CITBench diagnostics. See
[Processing reproduction](processing/README.md) for commands and data setup.


## Install

```bash
pip install -e .                          # product SDK, from the repo root
pip install -e packages/tableflow-bench    # this package
```

## Testing

```bash
pytest packages/tableflow-bench/extraction/tests
pytest packages/tableflow-bench/processing/tests
pytest packages/tableflow-bench/analysis/tests
pytest packages/tableflow-bench/visualization/tests
pytest packages/tableflow-bench/pipeline/tests
```
