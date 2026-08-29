# tableflow-bench

Benchmark, offline-scoring, and regression tooling for the `tableflow` product
SDK. This package depends on `dataflow-table-sdk` (`tableflow`) and is where
everything needed to score a route against a dataset or replay a full
pipeline belongs — none of which a product deployment needs to install.

## Module Evaluation

The analysis and visualization runners are independent of the full pipeline.
Benchmark payloads stay in the ignored `data/` folders and resumable JSONL
records and summaries are written under `runs/`.

```bash
python packages/tableflow-bench/scripts/download_benchmarks.py --all

# DABench (257) with the fixed Sonnet model
for agent in our claude codex; do
  nohup python -m tableflow_bench.analysis.runner \
    --agent "$agent" --benchmark dabench \
    --data-root packages/tableflow-bench/analysis/data/raw \
    --output-root runs/analysis --model claude-sonnet-5 --concurrency 16 \
    > "runs/analysis-${agent}-dabench.log" 2>&1 &
done

# T2RBench uses --benchmark t2rbench --sample-size 100.
# VisEval uses python -m tableflow_bench.visualization.runner --agent our ...

# Or launch the complete 9-job primary matrix after downloads succeed:
nohup python packages/tableflow-bench/scripts/run_matrix.py \
  --concurrency 16 > runs/matrix.log 2>&1 &
```

`claude` and `codex` invoke their headless CLIs with no write/network tools;
`our` calls the module entry points directly. Each result row records task id,
model, prompt hash, latency, token usage, cost, and failure type. Use
`scripts/make_report.py` to aggregate summaries. API rates can be overridden
with `TABLE_PRICE_JSON`; credentials are read from `TABLE_API_URL` /
`TABLE_API_KEY` and are never written to disk.

To retry only failed or missing tasks in an existing run, add `--resume` to the
corresponding module runner. Successful rows are retained and the summary is
recomputed after the retry.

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

This layout is currently an empty skeleton — previous bench code (HDR-Bench
runner, RITBench/SpreadsheetBench baselines and offline scorers, DataCrossBench
batch runner, the full-pipeline runner) was removed during a repository
cleanup and is being rebuilt into this structure.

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
