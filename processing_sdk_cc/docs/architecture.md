# Processing SDK Architecture

The stable product API is `processing_sdk_cc.v2.ProcessingWorkflowV2`.

| Layer | Public responsibility | Implementation |
| --- | --- | --- |
| Contract | Task, preview, run, and validation types | `v2/contracts.py` |
| Profile | Public manifest and data/workbook profile | `v2/stages/profile.py` |
| Plan | IR, schema, optimizer, engine, incremental route | `v2/stages/plan.py` |
| Execute | Claude Agent SDK, step workers, sandbox | `v2/workflow.py` -> `internal/runtime` |
| Validate | Read-only evidence summary | `v2/stages/validate.py` |
| Policy | Allowed and forbidden runtime behavior | `v2/policy.py` |
| Benchmark | Datasets, scorers, manifests, comparisons | `internal/bench` |

The `internal` package contains the tested implementation and may evolve
without changing the V2 API. Benchmark scorers never feed gold or evaluator
diffs back into runtime generation or repair.

See [processing_v2_architecture.md](processing_v2_architecture.md) for the full
workflow, absorbed experiments, extension checklist, and Mermaid diagram.
