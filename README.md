# DataFlow Table SDK

DataFlow Table SDK is a unified, Claude Agent SDK–based system for end-to-end
table workflows. It combines four specialized routes behind one natural-language
entry point:

- **extraction** — query structured data out of datasources (CSV / SQLite / Parquet) with SQL
- **processing** — clean / reshape / transform tabular files by generating and executing Python
- **analysis** — answer analytical questions over heterogeneous data with adaptive direct, focused, or deep routes
- **visualization** — render charts (bar / line / scatter / histogram) from tabular data with an LLM planner

Each route is a self-contained pipeline with its own orchestrator agent,
sub-agents, and tools, and can be used independently. A thin **router agent**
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
       ├─ run_processing     → ProcessingClaudeSDKEntry    (8 sub-agents + hygiene/sandbox/finalizers)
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
├── examples/                # quickstart, end-to-end smoke check, and pytest suite
└── docs/                    # benchmarks and external docs
```

## Install

Create a Python 3.10+ environment (conda or venv), then install in editable mode.
Core and optional dependencies are declared in `pyproject.toml`.

```bash
git clone https://github.com/OpenDCAI/DataFlow-Table_SDK.git
cd DataFlow-Table_SDK

conda create -n tableflow python=3.11 -y && conda activate tableflow   # or use a venv

pip install -e .                   # core runtime deps
pip install -e ".[vision]"         # optional: image extraction / image analysis
```

## Configure

Provide an Anthropic-compatible endpoint via environment variables:

```bash
export DF_API_URL="http://127.0.0.1:18080"
export DF_API_KEY="<YOUR_API_KEY>"
```

Optionally, set the per-route model names:

```bash
export DF_PROCESSING_SDK_MODEL="claude-sonnet-4-6-thinking"
export EXTRACTION_SDK_MODEL="claude-sonnet-4-6"
export INSIGHT_SDK_MODEL="claude-sonnet-4-6"
```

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

## Web UI (chat)

A chat-style web frontend in [`webapp/`](webapp/) for uploading files,
describing tasks in natural language, and downloading results.

```bash
pip install -e ".[web]"
uvicorn webapp.backend.main:app --host 0.0.0.0 --port 8001

cd webapp/frontend && npm install && npm run dev  # :5173
```

Local single-user tool, no auth — do not expose to the public internet.

---

# Processing Route Reference

The sections below document the table-processing route (`tableflow.processing`) in
detail. The extraction and analysis routes are documented in
[src/tableflow/extraction/README.md](src/tableflow/extraction/README.md) and
[src/tableflow/analysis/README.md](src/tableflow/analysis/README.md).

## What This Route Is

This route keeps the table-processing idea of "inspect real
files, write code, execute code, check artifacts, repair bounded failures", but
the control path is driven by Claude Agent SDK:

```text
public task + public input files
  -> compact public profile
  -> main Claude SDK orchestrator
  -> specialist subagents
  -> public MCP tools
  -> generated Python script
  -> hygiene sanitizer
  -> fixed sandbox execution
  -> CSV/workbook finalizers
  -> bounded repair when allowed
  -> transcript + run_summary + artifact hashes
```

The runtime does not read benchmark gold answers or evaluator feedback.
Gold/evaluator output is used only after finalization for offline reporting.

`tableflow.processing` is the public package to import. `tableflow.processing.internal`
contains the current implementation modules. This keeps the public framework
compact while preserving the behavior used for the reported experiments.

## Main Runtime Flow

```text
ProcessingClaudeSDKEntry
  -> StandaloneRunner
  -> copy public inputs into isolated workspace
  -> build compact CSV/workbook profile
  -> lesson replay / script replay lookup
  -> Claude SDK Orchestrator
       -> intent_profiler
       -> plan_decomposer
       -> csv_rule_binder
       -> csv_schema_projector
       -> csv_numeric_order_reviewer
       -> workbook_editor
       -> code_generator
       -> artifact_finalizer
  -> final Python script payload
  -> code hygiene / sanitizer
  -> fixed Python sandbox execution
  -> CSV / workbook public finalizer
  -> preservation gate / bounded repair
  -> run_summary.json + transcript.json + artifact hashes
  -> optional offline benchmark scorer after finalization
```

The runtime context includes public task text, public input files, public
schema/profile, tool observations, generated code, execution logs, and public
artifact checks. It excludes benchmark evaluator output and gold answers.

## Main And Specialist Agents

| Component | Responsibility |
| --- | --- |
| `Orchestrator` | Main Claude SDK agent. Builds context, calls tools/subagents, merges reports, and produces the final processing script. |
| `intent_profiler` | Identifies objective, input files, output constraints, ambiguity, and columns/ranges that need inspection. |
| `plan_decomposer` | Decomposes the task into executable steps such as join, groupby, sort, filter, formula edit, range edit, or projection. |
| `csv_rule_binder` | Binds CSV-specific row lifecycle, mapping tables, join/groupby grain, and final projection. |
| `csv_schema_projector` | Checks output columns, helper cleanup, pivot direction, source-column deletion/replacement, and final column order. |
| `csv_numeric_order_reviewer` | Reviews numeric definitions, rounding, z-score/min-max behavior, sort direction, tie-breaks, and missing-value policy. |
| `workbook_editor` | Handles workbook tasks, including sheet/range localization, value/formula/style distinction, and workbook structure preservation. |
| `code_generator` | Writes final Python from public evidence and the planned operations. |
| `artifact_finalizer` | Checks output path, helper cleanup, CSV/workbook output discipline, and artifact availability. |

The implementation uses Claude Agent SDK agent definitions. Some specialists
are also invoked through explicit prepass reports so the main orchestrator gets
structured task evidence before final code generation.

## Tools, Sandbox, And Hygiene

The route exposes an in-process MCP tool server with public-file access only.
Representative tool families:

- File/input discovery: `list_input_files`, `describe_tabular_input`
- Table inspection: `preview_rows`, `column_stats`, `value_counts`, `infer_join_keys`
- Workbook inspection: `inspect_workbook`, `inspect_sheet`, `formula_cells`

Generated Python runs in a fixed sandbox:

- copies public inputs to an isolated workspace
- enforces the `--input` and `--output_path_dir` interface
- captures stdout/stderr and return code
- collects output files and hashes
- writes run summaries and attempt artifacts

Robustness modules are grouped by responsibility:

- `hygiene/code/parts`: code-level hygiene, such as CLI arguments, merge suffix
  risks, duplicate payload joins, dtype issues, path handling, and workbook
  write hazards.
- `finalizers/csv/parts`: CSV output cleanup, such as schema/order, projection,
  public numbering rules, helper-column cleanup, and final output shape.
- `finalizers/workbook/parts`: workbook output cleanup, such as header-driven
  lookup, interval lookup, matrix fill, rectangular range writes, formula/range
  discipline, and workbook preservation.
- `experience_replay.py`, `lesson_registry.py`, `hygiene_memory.py`: reusable
  lessons selected by task text, schema, operation family, and risk pattern.
- `preservation_gate.py`: prevents repair/finalization from degrading already
  valid artifacts.

Lesson replay is organized as reusable experience. It is not a task-id fallback
and it does not inject expected answer values.

## Minimal Independent Quickstart

This quickstart checks the standalone single-task runtime. It does not require
benchmark evaluator files.

Windows PowerShell:

```powershell
New-Item -ItemType Directory -Force -Path examples/minimal | Out-Null
@"
name,score
alice,3
bob,7
cara,5
"@ | Set-Content -Encoding UTF8 examples/minimal/input.csv

@"
Read input.csv and write gt.csv containing only rows with score >= 5.
Preserve columns name,score and sort by score descending.
"@ | Set-Content -Encoding UTF8 examples/minimal/task.txt

python -m tableflow.processing.bench.run_task `
  --task-file examples/minimal/task.txt `
  --input examples/minimal/input.csv `
  --output-dir runs/minimal `
  --model $env:DF_PROCESSING_SDK_MODEL `
  --base-url $env:DF_API_URL `
  --api-key $env:DF_API_KEY `
  --repair-rounds 1
```

Expected output artifact:

```text
runs/minimal/attempts/attempt_1/output/gt.csv
```

Expected CSV content:

```csv
name,score
bob,7
cara,5
```

The task runner writes:

- `run_summary.json`
- `transcript.json`
- `attempts/attempt_*/solution.py`
- `attempts/attempt_*/solution.hygiene.py` when sanitizer patches code
- `attempts/attempt_*/output/*`
- artifact hashes and SDK token usage

## Benchmark Smoke Commands

Important: the SDK route itself is packaged here. Benchmark offline scoring
requires benchmark datasets and evaluator code outside this branch. If those
paths are missing, the route can still generate artifacts, but offline benchmark
scores cannot be reproduced from this repository alone.

RITBench smoke:

```bash
python -m tableflow.processing.bench.run_benchmark_smoke \
  --dataset ritbench \
  --dataset-root path/to/RITBench_sample \
  --tasks T001 T002 T003 \
  --output-root runs/ritbench_smoke \
  --model "$DF_PROCESSING_SDK_MODEL" \
  --base-url "$DF_API_URL" \
  --api-key "$DF_API_KEY" \
  --repair-rounds 1 \
  --max-workers 1
```

SpreadsheetBench smoke:

```bash
python -m tableflow.processing.bench.run_benchmark_smoke \
  --dataset spreadsheetbench \
  --dataset-root path/to/SpreadsheetBench_verified_400_public \
  --tasks 10452 105-24 10747 \
  --spreadsheetbench-data-root path/to/spreadsheetbench_verified_400 \
  --spreadsheetbench-eval-path path/to/SpreadsheetBench-main/evaluation/evaluation.py \
  --output-root runs/spreadsheetbench_smoke \
  --model "$DF_PROCESSING_SDK_MODEL" \
  --base-url "$DF_API_URL" \
  --api-key "$DF_API_KEY" \
  --repair-rounds 1 \
  --max-workers 1
```

## Reported Accuracy

Use `Offline Success` as the benchmark correctness metric. `Runtime Success`
measures whether the route produced an accepted artifact; it is useful for
engineering stability but is not the same as benchmark correctness.

| Route | Dataset / Slice | Runtime Success | Offline Success |
| --- | --- | ---: | ---: |
| Multi-agent Claude SDK route | RITBench90 | 75/90 = 83.33% | 71/90 = 78.89% |
| Multi-agent Claude SDK route | SpreadsheetBench400 | 356/400 = 89.00% | 337/400 = 84.25% |
| Claude Code CLI baseline | RITBench90 | 28/90 = 31.11% | 22/90 = 24.44% |
| Claude Code CLI baseline | SpreadsheetBench400 | 358/400 = 89.50% | 161/400 = 40.25% |
| AutoGen baseline | RITBench90 | 6/90 = 6.67% | 4/90 = 4.44% |
| AutoGen baseline | SpreadsheetBench400 | 313/400 = 78.25% | 163/400 = 40.75% |

Additional OOD-style real table smoke:

| Evaluation Set | Runtime Success | Offline Exact Success |
| --- | ---: | ---: |
| 10 self-built public real-table tasks | 10/10 = 100.00% | 6/10 = 60.00% |

See [src/tableflow/processing/docs/accuracy_comparison.md](src/tableflow/processing/docs/accuracy_comparison.md)
for the full comparison table and notes.

## Current Interpretation

The multi-agent SDK route is stronger than directly applying general Claude
Code CLI or AutoGen to the same benchmark interface. The difference comes from
route-specific structure: table/workbook profiling, specialist subagents,
public tools, stable sandbox execution, artifact hygiene, finalizers, and
reusable lesson replay.

The main remaining gap is turning replay/route-union successes into stable
online successes. RITBench failures are concentrated in multi-step semantic
binding, normalized key merges, groupby grain, sort/tie-break, rounding, and
fallback policy. SpreadsheetBench failures are concentrated in workbook target
region identification, formula/value/style distinction, Excel recalculation,
and exact artifact preservation.

## Trust Boundary

- Runtime does not use benchmark evaluator output or gold answers.
- Gold/evaluator results are used only after finalization for offline reporting.
- Lesson replay is selected from public task/schema/risk features.
- Private API keys must be supplied through environment variables.
- Generated artifacts are written under `runs/` or `artifacts/`, both ignored by
  git.

## Troubleshooting

| Symptom | Likely Cause | Fix |
| --- | --- | --- |
| `401` or `403` from model endpoint | API key or endpoint is wrong | Check `DF_API_URL` and `DF_API_KEY`. |
| `503 no available accounts` | Upstream account rate-limited | Wait for account recovery or switch to an available mapped model/key. |
| Benchmark smoke runs but scoring fails | Evaluator/data paths are missing | Provide `--dataset-root`, `--spreadsheetbench-data-root`, and evaluator path. |
| `gt.csv` missing | Generated code did not follow output contract | Check `transcript.json`, `solution.py`, and `stderr` in the attempt directory. |
| Workbook formulas score as empty | Excel formula cache not recalculated | Enable Excel recalculation in the benchmark environment when available. |
