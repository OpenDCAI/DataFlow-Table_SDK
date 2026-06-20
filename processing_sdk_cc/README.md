# DataFlow Table Processing SDK-CC

`processing_sdk_cc` is the public framework package for the multi-agent Claude Agent
SDK processing route. It keeps the full execution flow in a compact structure
similar to `DataFlow-Table_SDK/analysis`.

The stable implementation lives under `processing_sdk_cc.internal`. Public code
should import the framework layer first; `internal` is present so this standalone
folder can run without depending on the historical experiment tree.

## Directory Layout

```text
processing_sdk_cc/
  processing_entry.py      # Public entry: ProcessingTask -> run_task
  config.py                # Model, endpoint, budget, sandbox settings
  agents/
    orchestrator.py        # Main Claude SDK orchestrator
    subagents.py           # CSV/workbook/code/critic/repair-style specialists
  prompts/
    system_prompts.py      # Route prompts and guardrail instructions
  tools/
    processing_tools.py    # Public MCP table/workbook tools
  sandbox/
    python_runner.py       # Stable generated-code execution
  hygiene/
    code_sanitizer.py      # Low-cost code hygiene before execution
  memory/
    experience_replay.py   # Reusable lessons and failure patterns
    lesson_registry.py     # Compact lesson registry
    script_replay.py       # Optional public-fingerprint script replay
  finalizers/
    csv_finalizer.py       # CSV normalization/finalization
    workbook_finalizer.py  # Workbook normalization/finalization
  runtime/
    runner.py              # Preserved full execution flow
  bench/
    run_task.py
    run_benchmark_smoke.py
  docs/
    architecture.md
```

## Execution Flow

```text
ProcessingTask
  -> compact public profile
  -> lesson/script replay lookup
  -> Claude SDK orchestrator + specialist subagents
  -> solution.py
  -> code hygiene sanitizer
  -> stable Python sandbox
  -> CSV/workbook public finalizers
  -> bounded repair when allowed
  -> transcript.json + run_summary.json + artifacts
```

## Why This Shape

The older experimental tree grew around benchmark iterations, so the runtime,
reports, guardrails, replay logic, and benchmark scripts were hard to scan.
This package separates the route by responsibility:

- `agents` decides and writes.
- `tools` exposes public file inspection.
- `sandbox` executes generated code.
- `hygiene` prevents avoidable code failures.
- `memory` recalls reusable lessons without task-id fallbacks.
- `finalizers` normalize output artifacts.
- `runtime` connects the flow end to end.
- `bench` keeps evaluation entry points out of product runtime.

## Minimal Use

```python
from pathlib import Path

from processing_sdk_cc import ProcessingClaudeSDKEntry, ProcessingTask

task = ProcessingTask(
    task_id="example",
    task_objective="Transform the input table and write gt.csv.",
    input_paths=[Path("input.csv")],
    output_dir=Path("runs/example"),
)

result = ProcessingClaudeSDKEntry().run_task(task)
print(result.runtime_accepted, result.output_path)
```

## Behavior Guarantee

This project preserves the current execution chain and exposes it in a clearer
structure so future refactors can replace one layer at a time without losing the
known route.
