# TableFlow Processing

Claude Agent SDK workflow for cleaning, reshaping, and transforming CSV and
workbook files. A task and its input files go through profiling, planning,
generated-code execution, validation, and bounded repair — every stage keeps
its output inspectable rather than treating the model as a black box that
directly emits a finished file.

## Workflow

```text
task + input files
  -> profile                    public input manifest, CSV/workbook profile
  -> semantic Tabular IR        join keys, row grain, filters, output schema
  -> ordered schema plan        final expected columns and order
  -> cost/cardinality optimizer physical engine choice (pandas/DuckDB/openpyxl)
  -> orchestrator + sub-agents  direct or incremental code generation
  -> sandbox execution          isolated workspace, captured stdout/stderr
  -> validation                 plan, semantic, workbook, and artifact checks
  -> bounded repair              only when validation finds a fixable gap
  -> output artifact + full trajectory
```

The optimizer may pick a cheaper physical engine for the same plan, but it
cannot change public join keys, rule order, row grain, filters, null
semantics, or the output schema — the plan is the contract; the engine is an
implementation detail.

## Design Rationale

Processing tasks fail in different ways than extraction or analysis tasks:
the model can misread which columns survive a pivot, silently drop a helper
column, or produce code that runs but writes the wrong shape. The design
responds to this with two ideas: separate deterministic planning from model
execution, and use specialist sub-agents shaped around the concrete failure
modes rather than one generalist agent per file.

**Planning is deterministic and inspectable before any model call.**
`profile` and the semantic IR/schema-plan stages read the input files
directly and require no model — an application can preview the intended
execution route and expected schema before spending provider budget, and
compare it against the task's actual requirement.

**Specialist sub-agents map to specific error classes**, not to pipeline
stages for their own sake:

| Sub-agent | Responsibility |
| --- | --- |
| `intent_profiler` | objective, input files, output constraints, ambiguity |
| `plan_decomposer` | decomposes the task into join/groupby/sort/filter/formula/range/projection steps |
| `tabular_optimizer` | picks the physical engine and evaluates incremental execution |
| `csv_rule_binder` | row lifecycle, mapping tables, join/groupby grain, final projection |
| `csv_schema_projector` | output columns, helper cleanup, pivot direction, column order |
| `csv_numeric_order_reviewer` | rounding, z-score/min-max, sort direction, tie-breaks, missing-value policy |
| `workbook_editor` | sheet/range localization, value/formula/style distinction, structure preservation |
| `code_generator` | writes the final Python from the accumulated evidence |
| `artifact_finalizer` | output path, helper cleanup, artifact availability |

Each of these corresponds to a way a processing task has actually gone wrong
in practice — a wrong join grain, a leaked helper column, a formula
overwritten by its computed value. Giving each failure mode its own
specialist keeps the main orchestrator's context focused on assembling
evidence and generating code, rather than re-deriving all of these checks
inline for every task.

**Repair is bounded and evidence-gated**, not a free retry loop: a
preservation gate blocks any repair or finalization step from degrading an
already-valid artifact, and repair only fires when validation surfaces a
concrete, fixable gap.

## Public Boundary

Improvements the runtime can make: prompt and task-contract clarification,
public data profiling, semantic IR/schema/join-cardinality/physical
planning, public-only validation and evidence-gated lessons, bounded model
repair, workbook and artifact preservation.

The runtime does not read benchmark gold answers or evaluator feedback
during execution, and does not branch on task identity. Lesson replay is
selected from public task/schema/risk features — it is reusable experience,
not a lookup keyed by task id.

The default output filename (when the task text doesn't request one) is
`ProcessingTask.default_output_name`, which stays `gt.csv` unless a caller
overrides it. RITBench/SpreadsheetBench offline scorers key off that exact
name, so bench callers never change it; the system router passes a more
descriptive default for product use instead of touching the benchmark
convention.

## Package Layout

```text
processing/
  entry.py            ProcessingClaudeSDKEntry, ProcessingTask (task entry)
  config.py            provider and runtime configuration
  agents/
    orchestrator.py    main Claude SDK agent: context building, tool/subagent
                        calls, report merging, final script assembly
    subagents.py         sub-agent definitions (see table above)
  tools/               MCP tools: file/input discovery, table/workbook inspection
  sandbox/             fixed Python sandbox: isolated workspace, --input/
                        --output_path_dir contract, output hashing
  hygiene/             code-level hygiene (CLI args, merge-suffix risks,
                        dtype issues, path handling, workbook write hazards)
  finalizers/           CSV/workbook output cleanup (schema/order, numbering
                          rules, helper-column cleanup, workbook preservation)
  memory/                experience replay, lesson registry, hygiene memory
  runtime/                standalone runner and compatibility facade
  v2/                     layered public API: deterministic preview facade
    contracts.py           typed preview and run results
    policy.py                general-capability boundary
    workflow.py               preview and online execution facade
    stages/                    profile / plan / validate stage contracts
```

## Configuration

```bash
export DF_PROCESSING_SDK_MODEL="claude-sonnet-4-6"
export DF_API_URL="http://127.0.0.1:18080"
export DF_API_KEY="<key>"
```

| Environment variable | Purpose |
| --- | --- |
| `DF_PROCESSING_SDK_INCREMENTAL_EXECUTION` | `off` \| `auto` \| `force` |
| `DF_PROCESSING_SDK_REPAIR_ROUNDS` | bounded repair round count |
| `DF_PROCESSING_SDK_SEMANTIC_GATE` | enable semantic validation gate |
| `DF_PROCESSING_SDK_PUBLIC_FINALIZER_MODE` | `contract_only` \| `off` |

## Usage

Deterministic preview — reads inputs and builds the planning artifacts
without contacting a model provider:

```python
from pathlib import Path

from tableflow.processing import ProcessingClaudeSDKConfig, ProcessingTask
from tableflow.processing.v2 import ProcessingWorkflowV2

task = ProcessingTask(
    task_id="customer-summary",
    task_objective=(
        "Left join input1 to input2 using customer_id, aggregate amount by "
        "region, and write gt.csv."
    ),
    input_paths=[Path("customers.csv"), Path("orders.csv")],
    output_dir=Path("runs/customer-summary"),
)

workflow = ProcessingWorkflowV2(ProcessingClaudeSDKConfig())
preview = workflow.preview(task)

print(preview.planning.execution_route["primary_engine"])
print(preview.planning.schema_plan["final_expected_schema"])
```

Online execution:

```python
result = workflow.run(task)

print(result.validation.runtime_accepted)
print(result.validation.artifact_paths)
print(result.run.transcript_path)
```

Runtime acceptance is an artifact-safety signal, not a correctness
guarantee — correctness must still be checked against the task's own
requirement.

Backward-compatible single-task entry:

```python
from tableflow.processing import ProcessingClaudeSDKEntry, ProcessingTask

result = ProcessingClaudeSDKEntry().run_task(task)
```
