# DataFlow Table Processing Multi-Agent Claude SDK Route

This branch contains a standalone processing route for DataFlow Table tasks
implemented with Claude Agent SDK. The route is organized as a framework-first
project, with a main orchestrator agent, specialist subagents, public table and
workbook tools, a fixed Python sandbox, code hygiene, public finalizers, lesson
replay, and offline benchmark reporting.

The goal of this branch is to make the processing route easy to read, run, and
integrate into the larger DataFlow Table system.

## What This Branch Contains

```text
.
├── README.md
├── pyproject.toml
├── requirements.txt
├── configs/
│   └── preservation/
│       └── dual_online_preservation_gate.json
└── processing_sdk_cc/
    ├── processing_entry.py          # public entry point
    ├── config.py                    # model/API/runtime config
    ├── agents/                      # orchestrator and subagent wrappers
    ├── prompts/                     # route prompt entry points
    ├── tools/                       # public MCP table/workbook tools
    ├── sandbox/                     # generated-code execution wrapper
    ├── hygiene/                     # code sanitizer wrapper
    ├── memory/                      # lesson replay and script replay wrappers
    ├── finalizers/                  # CSV/workbook finalizer wrappers
    ├── runtime/                     # end-to-end runner wrapper
    ├── bench/                       # task and benchmark smoke CLIs
    ├── docs/
    │   ├── architecture.md
    │   └── accuracy_comparison.md
    └── internal/                    # implementation modules backing this route
```

`processing_sdk_cc` is the public package. `processing_sdk_cc/internal` contains
the current implementation modules. This keeps the visible framework compact
while preserving the execution behavior that was used for the reported runs.

## Runtime Flow

```text
ProcessingTask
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
  -> bounded repair when allowed
  -> transcript + run_summary + artifact hashes
  -> optional offline benchmark scorer after finalization
```

Runtime uses public task text, public input files, public schema/profile,
execution logs, generated artifacts, and public finalization reports. Benchmark
evaluator outputs and gold answers are not used by the agent runtime. They are
only used after finalization for offline reporting.

## Agent Structure

| Component | Role |
| --- | --- |
| `Orchestrator` | Main Claude SDK agent. Builds context, calls tools/subagents, merges reports, and produces the final processing script. |
| `intent_profiler` | Identifies task objective, input files, output constraints, ambiguous fields, and columns/ranges that require inspection. |
| `plan_decomposer` | Breaks the task into executable steps such as join, groupby, sort, filter, formula edit, range edit, or projection. |
| `csv_rule_binder` | Binds CSV rules such as row lifecycle, mapping tables, join/groupby grain, and final projection. |
| `csv_schema_projector` | Checks output columns, helper-column cleanup, pivot direction, source-column deletion/replacement, and final column order. |
| `csv_numeric_order_reviewer` | Reviews numeric definitions, rounding, z-score/min-max behavior, sort direction, tie-breaks, and missing-value policy. |
| `workbook_editor` | Handles workbook tasks, including sheet/range localization, value/formula/style distinction, and workbook structure preservation. |
| `code_generator` | Writes the final Python script from public evidence and the planned operations. |
| `artifact_finalizer` | Checks output path, helper cleanup, CSV/workbook output discipline, and final artifact availability. |

The implementation uses Claude Agent SDK agent definitions and explicit
specialist prepasses where useful. The prepass output is a structured report
that is fed back into the main orchestrator before final code generation.

## Tools And Sandbox

The route uses an in-process MCP tool server with a public-file whitelist. The
main tool families are:

- File and input discovery: `list_input_files`, `describe_tabular_input`
- Table inspection: `preview_rows`, `column_stats`, `value_counts`, `infer_join_keys`
- Workbook inspection: `inspect_workbook`, `inspect_sheet`, `formula_cells`

Generated code is executed by a fixed Python sandbox. The sandbox copies public
inputs into an isolated workspace, enforces the `--input` and
`--output_path_dir` interface, captures stdout/stderr, collects output files,
and records artifact hashes.

## Hygiene, Finalizer, And Lesson Replay

The route separates robustness mechanisms into small responsibility groups:

- `hygiene/code/parts`: code-level hygiene, including import format, missing
  CLI arguments, merge suffix risks, duplicate payload merge, dtype issues,
  path handling, and workbook write hazards.
- `finalizers/csv/parts`: CSV output cleanup, including schema/order,
  projection, public numbering rules, helper-column cleanup, and final output
  shape.
- `finalizers/workbook/parts`: workbook output cleanup, including header-driven
  lookup, interval lookup, matrix fill, rectangular range writes, formula/range
  discipline, and workbook preservation.
- `experience_replay.py`, `lesson_registry.py`, `hygiene_memory.py`: reusable
  historical lessons selected by task text, schema, operation family, and risk
  pattern.
- `preservation_gate.py`: protects previously valid artifacts from being
  degraded by repair or finalization.

Lessons are represented as reusable, explainable experience. They are not
task-id fallback paths and they are not hidden gold-answer prompts.

## Install

```bash
git clone https://github.com/OpenDCAI/DataFlow-Table_SDK.git
cd DataFlow-Table_SDK
git checkout wsh/multi-agent-sdk-v1

pip install -e .
pip install -r requirements.txt
```

## Configure Model Endpoint

Use an Anthropic-compatible endpoint. Do not hard-code private keys in code or
committed config files.

Windows PowerShell:

```powershell
$env:DF_API_URL = "http://127.0.0.1:18080/v1/messages"
$env:DF_API_KEY = "<YOUR_LAB_API_KEY>"
$env:DF_PROCESSING_SDK_MODEL = "claude-sonnet-4-6-thinking"
$env:DF_PROCESSING_SDK_REPAIR_ROUNDS = "1"
$env:DF_PROCESSING_SDK_MAX_TURNS = "24"
```

Linux/macOS:

```bash
export DF_API_URL="http://127.0.0.1:18080/v1/messages"
export DF_API_KEY="<YOUR_LAB_API_KEY>"
export DF_PROCESSING_SDK_MODEL="claude-sonnet-4-6-thinking"
export DF_PROCESSING_SDK_REPAIR_ROUNDS=1
export DF_PROCESSING_SDK_MAX_TURNS=24
```

## Run One Task

```bash
python -m processing_sdk_cc.bench.run_task \
  --task-file path/to/task.txt \
  --input path/to/input.csv \
  --output-dir runs/example \
  --model claude-sonnet-4-6-thinking \
  --base-url "$DF_API_URL" \
  --api-key "$DF_API_KEY" \
  --repair-rounds 1
```

The task runner writes:

- `run_summary.json`
- `transcript.json`
- `attempts/attempt_*/solution.py`
- `attempts/attempt_*/solution.hygiene.py` when sanitizer patches code
- `attempts/attempt_*/output/*`
- artifact hashes and SDK token usage

## Run Benchmark Smoke

RITBench smoke:

```bash
python -m processing_sdk_cc.bench.run_benchmark_smoke \
  --dataset ritbench \
  --dataset-root path/to/RITBench_sample \
  --tasks T001 T002 T003 \
  --output-root runs/ritbench_smoke \
  --model claude-sonnet-4-6-thinking \
  --base-url "$DF_API_URL" \
  --api-key "$DF_API_KEY" \
  --repair-rounds 1 \
  --max-workers 1
```

SpreadsheetBench smoke:

```bash
python -m processing_sdk_cc.bench.run_benchmark_smoke \
  --dataset spreadsheetbench \
  --dataset-root path/to/SpreadsheetBench_verified_400_public \
  --tasks 10452 105-24 10747 \
  --spreadsheetbench-data-root path/to/spreadsheetbench_verified_400 \
  --spreadsheetbench-eval-path path/to/SpreadsheetBench-main/evaluation/evaluation.py \
  --output-root runs/spreadsheetbench_smoke \
  --model claude-sonnet-4-6-thinking \
  --base-url "$DF_API_URL" \
  --api-key "$DF_API_KEY" \
  --repair-rounds 1 \
  --max-workers 1
```

The benchmark command can run the SDK route standalone. Offline scoring depends
on the corresponding evaluator files and dataset roots being available.

## Reported Accuracy

| Route | Dataset / Slice | Runtime Success | Offline Success |
| --- | --- | ---: | ---: |
| Multi-agent Claude SDK route | RITBench90 | 75/90 = 83.33% | 71/90 = 78.89% |
| Multi-agent Claude SDK route | SpreadsheetBench400 | 356/400 = 89.00% | 337/400 = 84.25% |
| Claude Code CLI baseline | RITBench90 | 28/90 = 31.11% | 22/90 = 24.44% |
| Claude Code CLI baseline | SpreadsheetBench400 | 358/400 = 89.50% | 161/400 = 40.25% |
| AutoGen baseline | RITBench90 | 6/90 = 6.67% | 4/90 = 4.44% |
| AutoGen baseline | SpreadsheetBench400 | 313/400 = 78.25% | 163/400 = 40.75% |

Runtime success means the route produced an accepted artifact under the runtime
protocol. Offline success means the final artifact passed the benchmark scorer
after finalization. The two metrics are intentionally reported separately.

Additional OOD-style real table smoke:

| Evaluation Set | Runtime Success | Offline Exact Success |
| --- | ---: | ---: |
| 10 self-built public real-table tasks | 10/10 = 100.00% | 6/10 = 60.00% |

See [processing_sdk_cc/docs/accuracy_comparison.md](processing_sdk_cc/docs/accuracy_comparison.md)
for the full comparison table and notes.

## Current Interpretation

The multi-agent SDK route is stronger than directly applying general Claude
Code CLI or AutoGen to the same benchmark interface. The difference comes from
the route-specific processing structure: table/workbook profiling, specialist
subagents, public tools, stable sandbox execution, artifact hygiene, finalizers,
and reusable lesson replay.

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
