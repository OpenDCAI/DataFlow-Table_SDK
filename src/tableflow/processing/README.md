# TableFlow Processing

Processing turns a public table/workbook instruction into an inspectable
Python candidate, executes it in an isolated workspace, and selects an output
using observed evidence. The public entry points remain
`ProcessingClaudeSDKEntry`, `ProcessingTask`, and `ProcessingWorkflowV2`.

## Default workflow

```text
public task + staged input copies
  -> literal file/table/workbook profile
  -> one semantic owner submits a typed OperationGraph
  -> optional TaskFormulaGraph for formula relationships
  -> complete Python CLI candidate
  -> syntax + destructive-write safety checks
  -> credential-free, path-bounded process execution
  -> output/readability/input-hash checks
  -> formula graph + typed write-set workbook diff
  -> monotonic candidate ledger
  -> at most the configured bounded evidence-only repair
  -> artifact + complete audit trajectory
```

The runtime deliberately separates facts from hypotheses:

- safety, execution results, and observed artifact differences may hard-block;
- exact public text and inspected schema may bind a target;
- a model-grounded graph mismatch may request a bounded repair;
- regex task classification, historical lessons, and legacy semantic checks are
  shadow diagnostics and cannot reject, repair, or rank a candidate.

A candidate that executes successfully and leaves a readable artifact is
terminal for the task-local probe; the runtime does not request an ungrounded
second semantic variant. A candidate that saves a readable artifact and then
fails an objective post-save check remains a recoverable incumbent. One repair
may replace it only after clearing that observed blocker; otherwise the earlier
artifact is retained.

## Typed task representation

`OperationGraph` represents dependencies, exact public excerpts, sources,
targets, observable effects, and unresolved semantics. `action` is open-ended;
unknown wording does not have to fit a fixed classifier. The main model submits
the graph through `mcp__table_processing__submit_operation_graph`; the same
validated graph is returned in the final payload and lowered to the legacy
`operation_plan` view for compatibility.

Formula tasks can additionally return a `TaskFormulaGraph`. It retains a
recursive expression tree, exact source-cell bindings, target bindings,
periods, and units. The runtime extracts the candidate workbook's actual Excel
formula/reference graph and compares structure. It never pretends openpyxl has
recalculated Excel values: without an Excel-compatible engine, calculated
values remain `unknown`.

## Workbook inspection

Workbook bytes are never placed directly in the model context. The initial
context contains a token-bounded workbook profile and complete sheet catalog;
the model can then request exact ranges or formula pages. Inspection results
always report their returned A1 range, truncation state, and continuation
cursor.

Small workbooks use openpyxl. When aggregate worksheet XML exceeds 20 MB, the
same public inspection tools switch to a read-only OOXML stream so styled blank
cells and unrelated sheets are not materialized in memory. This applies to
workbook summaries, sheet previews, and pageable formula listings. Mutation
still happens in the isolated candidate process, so the streaming reader does
not change workbook write semantics.

## Workbook preservation

Explicit or schema-confirmed range/sheet targets form the write set. For a
bounded workbook edit, the runtime compares the input and candidate and rejects
observed changes outside that set, including cells, formulas, styles, sheets,
layout, tables/charts/embedded OOXML-part presence, and other preserved
objects. A file-level target explicitly authorizes a workbook-wide rewrite.
Candidate and unresolved targets never broaden write authority.

## Generated-code boundary

Generated scripts receive only staged public inputs and an output directory.
The process environment removes provider credentials, reads are restricted to
the input/candidate/Python library roots, writes are restricted to output and a
task-local temporary directory, and network/child-process entry points are
disabled. Input hashes are checked again after execution.

This process-local policy is defense in depth; deployments handling hostile
untrusted code should additionally use an OS container or equivalent kernel
boundary.

## Compatibility and legacy diagnostics

The deterministic Tabular IR, optimizer, workbook semantic compiler, hygiene
rewriters, lesson bank, and semantic-risk modules remain available for old
callers and offline comparison. They are not semantic authorities in the
default workflow:

- IR/optimizer/history are removed from the initial model prompt;
- legacy hygiene executes in shadow and never rewrites the candidate used for
  evaluation;
- the legacy workbook semantic compiler is off by default;
- incremental routing, explicit sub-agent prepasses, model routing, dual
  candidates, and best-of-N are opt-in;
- a repair prompt contains only execution/artifact facts and typed graph
  findings.

## Configuration

```bash
export DF_PROCESSING_SDK_MODEL="<provider-model>"
export DF_API_URL="http://127.0.0.1:18080"
export DF_API_KEY="<key>"
```

Important optional switches:

| Environment variable | Default | Purpose |
| --- | --- | --- |
| `DF_PROCESSING_SDK_INCREMENTAL_EXECUTION` | `off` | `off`, `auto`, or `force` legacy incremental route |
| `DF_PROCESSING_SDK_NODE_MODEL_ROUTING` | `0` | opt into multi-model node routing |
| `DF_PROCESSING_SDK_EXPLICIT_SUBAGENT_PREPASS` | `0` | opt into forced prepasses |
| `DF_PROCESSING_SDK_REPAIR_ROUNDS` | `1` | bounded repair count |
| `DF_PROCESSING_STABLE_SANDBOX` | `1` | process-local execution boundary |
| `DF_PROCESSING_SDK_WORKBOOK_SEMANTIC_ENGINE_V1` | `0` | legacy deterministic workbook compiler |

## Usage

```python
from pathlib import Path

from tableflow.processing import ProcessingClaudeSDKConfig, ProcessingTask
from tableflow.processing.v2 import ProcessingWorkflowV2

task = ProcessingTask(
    task_id="customer-summary",
    task_objective="Summarize amount by region and write gt.csv.",
    input_paths=[Path("orders.csv")],
    output_dir=Path("runs/customer-summary"),
)

workflow = ProcessingWorkflowV2(ProcessingClaudeSDKConfig())
result = workflow.run(task)
print(result.validation.runtime_accepted)
print(result.run.transcript_path)
```

Runtime acceptance means the candidate executed and passed the evidence the
runtime can actually prove. It is not an evaluator score and does not claim
unknown business semantics are correct.

## Tests

Core Processing tests are independent of benchmark adapters and datasets:

```bash
python -m unittest discover -s tests/processing -p "test_sdk_*.py" -v
```
