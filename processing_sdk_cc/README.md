# DataFlow Table Processing SDK

`processing_sdk_cc` is the Claude Agent SDK processing workflow for CSV and
workbook tasks. The production route turns public task text and public input
files into a profiled, planned, executed, validated, and repairable run.

Processing V2 adds a stable layered API over the existing production runtime.
It exposes deterministic planning separately from online model execution, so
applications can inspect the route before spending provider budget.

## Package Layout

```text
processing_sdk_cc/
  __init__.py              Public imports
  config.py                Provider and runtime configuration
  processing_entry.py      Backward-compatible task entry
  v2/                      New layered public API
    contracts.py           Typed preview and run results
    policy.py              General-capability boundary
    workflow.py            Preview and online execution facade
    stages/
      profile.py           Public input manifest and data profile
      plan.py              IR, schema, optimizer, and route decisions
      validate.py          Read-only validation summary
  runtime/                 Stable compatibility facade
  memory/                  Public lesson and skill interfaces
  bench/                   Reproducible benchmark entry points/manifests
  docs/                    Architecture and experiment evidence
  internal/                Production implementation details
```

Application code should import from `processing_sdk_cc` or
`processing_sdk_cc.v2`. Modules under `processing_sdk_cc.internal` are not a
stable integration surface.

## Workflow

```text
public task + files
  -> profile
  -> semantic Tabular IR
  -> ordered schema plan
  -> cost/cardinality optimizer
  -> pandas / DuckDB / openpyxl route
  -> direct or incremental code generation
  -> sandbox execution
  -> plan, semantic, workbook, and artifact validation
  -> bounded model repair
  -> output artifact + full trajectory
```

The optimizer may choose a cheaper physical engine. It cannot change public
keys, rule order, row grain, filters, null semantics, or output schema.

## Deterministic Preview

The preview reads public inputs and builds all deterministic planning artifacts.
It does not contact a model provider.

```python
from pathlib import Path

from processing_sdk_cc import ProcessingClaudeSDKConfig, ProcessingTask
from processing_sdk_cc.v2 import ProcessingWorkflowV2

task = ProcessingTask(
    task_id="customer-summary",
    task_objective=(
        "Left join input1 to input2 using customer_id, aggregate amount by "
        "region, and write gt.csv."
    ),
    input_paths=[Path("customers.csv"), Path("orders.csv")],
    output_dir=Path("runs/customer-summary"),
)

workflow = ProcessingWorkflowV2(
    ProcessingClaudeSDKConfig(model_name="openai/gpt-oss-120b")
)
preview = workflow.preview(task)

print(preview.planning.execution_route["primary_engine"])
print(preview.planning.schema_plan["final_expected_schema"])
print(preview.planning.incremental_route)
```

## Online Execution

```python
result = workflow.run(task)

print(result.validation.runtime_accepted)
print(result.validation.artifact_paths)
print(result.run.transcript_path)
```

The detailed result preserves every attempt and the public evidence used by
validators and repairs. Runtime acceptance is an artifact-safety signal;
benchmark correctness must be measured independently against the benchmark's
offline scorer.

## Backward Compatibility

Existing callers can keep the original entry:

```python
from processing_sdk_cc import ProcessingClaudeSDKEntry

result = ProcessingClaudeSDKEntry().run_task(task)
```

## Production Boundary

Allowed improvements:

- prompt and task-contract clarification
- public data profiling
- semantic IR, schema, join-cardinality, and physical planning
- public-only validation and evidence-gated lessons
- bounded model repair
- workbook and artifact preservation

Forbidden runtime behavior:

- task-id branches
- gold or evaluator-derived repair
- copying values from Expected/template answer sheets
- domain-column answer patches
- semantic finalizer output mutation
- benchmark-specific replay in the production route

Production finalizers support only `contract_only` and `off`.

## Configuration

Secrets stay in environment variables:

```powershell
$env:DF_LAB_API_URL="http://127.0.0.1:13000"
$env:DF_LAB_API_KEY="<key>"
$env:DF_PROCESSING_SDK_MODEL="openai/gpt-oss-120b"
```

Common controls:

```text
DF_PROCESSING_SDK_INCREMENTAL_EXECUTION=off|auto|force
DF_PROCESSING_SDK_REPAIR_ROUNDS=1
DF_PROCESSING_SDK_SEMANTIC_GATE=1
DF_PROCESSING_SDK_PUBLIC_FINALIZER_MODE=contract_only|off
```

## Verification

```powershell
python -m pytest tests/test_processing_v2_facade.py
python -m pytest tests/test_tabular_optimizer_pipeline.py tests/test_incremental_execution.py
python -m pytest tests/test_runtime_generalization_boundary.py tests/test_public_finalizer_mode_boundary.py
```

See [processing_v2_architecture.md](docs/processing_v2_architecture.md) for the
stage contracts, absorbed experiments, and extension rules.
