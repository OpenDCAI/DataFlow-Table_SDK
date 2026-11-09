# DataFlow Table SDK

DataFlow Table SDK is a unified agent system for end-to-end
table workflows. It combines four specialized routes behind one natural-language
entry point:

- **extraction** — query structured data out of datasources (CSV / SQLite / Parquet) with SQL
- **processing** — inspect, transform, and preserve tabular/workbook artifacts with an evidence-driven Python agent
- **analysis** — answer analytical questions over heterogeneous data with adaptive direct, focused, or deep routes
- **visualization** — render charts (bar / line / scatter / histogram) from tabular data with an LLM planner

Each route is a self-contained pipeline with its own runtime and tools, and can
be used independently. A thin **router agent**
sits on top: it reads the task, decides which routes to run and in what order,
then chains them automatically. The router also handles simple tasks and
out-of-scope questions directly without invoking any stage.

## System Architecture

```text
User task (natural language)
  └─ DataFlowSystem  →  router agent (complexity assessment)
       │  ├─ out-of-scope / simple → handle directly with Bash or text reply
       │  └─ complex data task → route to stages:
       ├─ run_extraction     → ExtractionEntry             (single agent + SQL tools)
       ├─ run_processing     → ProcessingClaudeSDKEntry    (persistent workspace + Python/native tools + explicit submit)
       ├─ run_analysis       → InsightEntry                (direct / focused / deep adaptive routes)
       └─ run_visualization  → render_chart / ECharts      (LLM planner + deterministic renderer)
```

The router holds no sub-agents of its own — each stage tool runs that route's
full pipeline. Products flow automatically between stages (an extracted CSV
feeds processing; a processed output folder feeds analysis or visualization).

The router classifies tasks into three categories:
1. **Out-of-scope** — general questions, greetings, concepts not related to data files → answered directly
2. **Simple data tasks** — head, dedup, sort, filter → handled with Bash + pandas directly
3. **Complex data tasks** — multi-step transforms, extraction, analysis, visualization → routed to stages

A **deep thinking** mode (`deep_thinking=True`) forces all data tasks to route
through stages, while still allowing direct answers for out-of-scope questions.

### Layout

```text
.
├── src/
│   └── tableflow/
│       ├── core/            # shared data loading, profiling, path & config helpers
│       ├── system/          # unified system layer (router agent + stage registry + prompts)
│       ├── extraction/      # SQL extraction route
│       ├── processing/      # table processing route
│       ├── analysis/        # heterogeneous-data insight route
│       └── visualization/   # chart rendering route (matplotlib + ECharts)
├── webapp/                  # chat-style web UI (FastAPI backend + React frontend)
├── examples/                # quickstart, end-to-end smoke check
└── packages/
    └── tableflow-bench/     # separate distribution: benchmark/experiment tooling (see below)
```

This repository holds two independently installable distributions. The root
package (`dataflow-table-sdk`, importable as `tableflow`) is the product SDK —
the four routes, the router, and the web app depend only on it. It carries no
benchmark datasets, offline scorers, or ablation tooling. `packages/tableflow-bench`
depends on the product package. Its Processing suite provides dataset loaders,
CLI baselines, official scoring and reports for SpreadsheetBench 2, SheetCopilot
and a CITBench diagnostic pilot. The other benchmark namespaces are placeholders; the four product
routes remain independently usable.

## Install

Create a Python 3.11+ environment (conda or venv), then install in editable mode.
Core and optional dependencies are declared in `pyproject.toml`.

```bash
git clone https://github.com/OpenDCAI/DataFlow-Table_SDK.git
cd DataFlow-Table_SDK

conda create -n tableflow python=3.11 -y && conda activate tableflow   # or use a venv

pip install -e .                   # core runtime deps
pip install -e ".[processing]"     # persistent-workspace Processing runtime
pip install -e ".[vision]"         # optional: image extraction / image analysis
```

## Configure

Configure the endpoint used by the selected route. The router and Claude SDK
routes require an Anthropic-compatible endpoint. Processing supports explicit
native Messages, Chat Completions and Responses protocols; see its
[runtime guide](src/tableflow/processing/README.md).

```bash
export DF_API_URL="http://127.0.0.1:18080"
export DF_API_KEY="<YOUR_API_KEY>"
```

Optionally, set the model. `DF_MODEL` is the single recommended entry point —
it propagates to every route and to the router unless overridden:

```bash
export DF_MODEL="claude-sonnet-4-6"
export DF_ROUTER_MODEL="claude-haiku-4-5"   # optional: cheaper/faster router model
```

Per-route overrides (`DF_PROCESSING_SDK_MODEL`, `EXTRACTION_SDK_MODEL`,
`INSIGHT_SDK_MODEL`) are still respected for backwards compatibility but are no
longer required.

Credential resolution order: `DF_API_KEY` → `ANTHROPIC_API_KEY` →
`ANTHROPIC_AUTH_TOKEN`; base URL `DF_API_URL` → `ANTHROPIC_BASE_URL`. The SDK
also exports the resolved `DF_API_*` values to the `ANTHROPIC_*` aliases used by
Claude Agent SDK. If you prefer a private file, create `config.local.py` at the
repo root and set `os.environ` there; it is gitignored and loaded automatically
after the tracked `config.py` template on `import tableflow`.

```python
# config.local.py
import os

os.environ["DF_API_URL"] = "http://127.0.0.1:18080"
os.environ["DF_API_KEY"] = "<YOUR_API_KEY>"
```

## Verify the install

```bash
python examples/smoke_all.py        # end-to-end self-check (needs a real key)
```

## Quickstart (unified system)

```python
from tableflow import DataFlowSystem

system = DataFlowSystem()

# The router decides which routes to run. Analysis-only here:
result = system.run(
    "Analyze the trends in this folder and summarize the key drivers.",
    {"data_folder": "./examples/minimal"},
)
print(result["final_text"])

# Full chain: extract → process → analyze
result = system.run(
    "Pull names and scores from the CSV, keep score >= 5, then summarize the result.",
    {
        "question": "name and score for each row",
        "datasource_specs": [
            {
                "name": "scores",
                "type": "csv",
                "connection_config": {"file_path": "examples/minimal/input.csv"},
            }
        ],
    },
)

# Deep thinking mode: force routing to stages for data tasks
result = await system.run_async(
    "保留前五行",
    {"input_paths": ["./data/example.csv"], "output_dir": "./output"},
    deep_thinking=True,
)
```

### Batch (parallel) tasks

```python
import asyncio
from tableflow import DataFlowSystem

system = DataFlowSystem()
tasks = [
    {"task": "Analyze folder A", "inputs": {"data_folder": "./a"}},
    {"task": "Analyze folder B", "inputs": {"data_folder": "./b"}},
]
results = asyncio.run(system.run_batch(tasks, max_concurrency=4))
```

`run_batch` runs independent tasks concurrently with a semaphore cap; a failing
task yields an error dict rather than aborting the batch.

### Extending with a new stage

Register a `StageSpec` — no router code changes needed:

```python
from tableflow import DataFlowSystem, default_registry, StageSpec

async def my_runner(inputs, context):
    ...
    return {"success": True}

registry = default_registry()
registry.register(StageSpec(
    name="export", description="Export results to a warehouse.",
    runner=my_runner, produces="export", consumes="insights",
))
system = DataFlowSystem(registry=registry)
```

### Using a single route directly

```python
from tableflow.extraction import ExtractionEntry
from tableflow.processing import ProcessingClaudeSDKEntry, ProcessingTask
from tableflow.analysis import InsightEntry
```

For the Processing route, install the `processing` extra. The existing system
and Web entry points use Processing's server environment configuration;
direct callers may pass `ProcessingClaudeSDKConfig` to its Entry instead.
Provider credentials and paid-call authorization must not be supplied in task
inputs. See the Processing README for the protocol and shared-budget settings.

## Web UI (chat)

A chat-style web frontend in [`webapp/`](webapp/) for uploading files,
describing tasks in natural language, and downloading results.

```bash
pip install -e ".[web]"
uvicorn webapp.backend.main:app --host 0.0.0.0 --port 8001

cd webapp/frontend && npm install && npm run dev  # :5173
```

Local single-user tool, no auth — do not expose to the public internet.

## Routes

Each route has its own README with pipeline details, agent/tool breakdowns,
and configuration knobs:

- [`src/tableflow/extraction/README.md`](src/tableflow/extraction/README.md) — SQL extraction (NL→SQL, single agent)
- [`src/tableflow/processing/README.md`](src/tableflow/processing/README.md) — persistent workspace, Python/native workbook tools, factual feedback and explicit submission
- [`src/tableflow/analysis/README.md`](src/tableflow/analysis/README.md) — heterogeneous-data insight (quick / standard / expanded routes)
- [`src/tableflow/visualization/README.md`](src/tableflow/visualization/README.md) — chart rendering (fast preview lane + LLM-planned conversation lane)
- [`webapp/README.md`](webapp/README.md) — chat web UI architecture

## Benchmark & Experiment Tooling

Processing dataset runners, baseline adapters, offline scorers and reports
live in the separate `tableflow-bench` distribution. It is importable as
`tableflow_bench.processing`; other route namespaces are reserved for future
benchmark suites:

```bash
pip install -e .                          # product SDK first
pip install -e packages/tableflow-bench    # then the bench tooling
```

See [packages/tableflow-bench](packages/tableflow-bench) for the layout and
usage.

## Contributing

Processing model-visible instructions and tool schemas are published in
[Processing guide](src/tableflow/processing/README.md#contracts-and-tests). The complete
[Processing evaluation guide](packages/tableflow-bench/processing/README.md)
covers installation, fixed official code assets, independent runs, scoring,
reporting, and offline verification. Benchmark datasets and generated results
are external to the code release.

See [CONTRIBUTING.md](CONTRIBUTING.md) for dev setup, project layout, and how
to register a new stage.

## License

Apache License 2.0 — see [LICENSE](LICENSE).
