# Processing V2 Architecture

## Purpose

Processing V2 gives product code a small, stable API while preserving the
tested implementation accumulated during benchmark iteration. It separates
deterministic reasoning artifacts from provider-dependent generation and keeps
evaluation code outside the production path.

## Main Flow

```mermaid
flowchart LR
    A["Public task contract"] --> B["Public profile"]
    B --> C["Tabular IR"]
    C --> D["Ordered schema plan"]
    D --> E["Cardinality and cost optimizer"]
    E --> F{"Execution route"}
    F -->|"bounded/simple"| G["Direct agent generation"]
    F -->|"multi-step/risky CSV"| H["Incremental step generation"]
    F -->|"relational or large"| I["DuckDB lowering"]
    F -->|"workbook mutation"| J["openpyxl targeted edit"]
    G --> K["Sandbox execution"]
    H --> K
    I --> K
    J --> K
    K --> L["Plan and semantic validation"]
    L --> M["Workbook and artifact validation"]
    M -->|"accepted"| N["Output and trajectory"]
    M -->|"public evidence failure"| O["Bounded repair context"]
    O --> G
```

## Stable Public Layers

### Profile

`processing_sdk_cc.v2.stages.profile` builds a public manifest and profiles CSV
or workbook inputs. The profile includes shape, schema, null/blank counts,
sample rows, key likelihood, compound-key statistics, workbook target regions,
and cross-table relationship candidates.

This stage has no provider dependency and does not consume `score_rule`, task
IDs, gold artifacts, evaluator output, or hidden expected values.

### Plan

`processing_sdk_cc.v2.stages.plan` produces:

- semantic Tabular IR nodes and dependencies
- ordered schema contracts after every node
- join-key and cardinality candidates
- row-grain, liveness, and branch-retention contracts
- pandas, DuckDB, or openpyxl physical routes
- a direct-versus-incremental generation decision

The physical optimizer can alter execution strategy only. Semantic fields are
fixed by public task text and public profiles.

### Execute

`ProcessingWorkflowV2.run()` delegates to the production Claude Agent SDK
runtime. It keeps the current orchestrator, specialists, generated-script
hygiene, sandbox, incremental worker, and bounded repair behavior. The V2
facade avoids a second implementation of the execution loop.

### Validate

Validation is orthogonal to code generation:

- plan conformance checks rule coverage and operation order
- semantic checks inspect public invariants, joins, grain, schema, and paths
- workbook checks protect formulas, styles, resources, sheet roles, and target
  mutation scope
- artifact checks require readable output under the declared output directory

Validators can accept, reject, or create public repair context. They do not
rewrite a semantically wrong result into an answer.

### Repair

Repair context is built from task text, public profiles, generated code,
execution output, and validator reports. Repairs are bounded by issue scope and
preserve unaffected logic. Gold and evaluator diffs are outside this boundary.

## Absorbed Experiments

| Experiment | V2 destination | Status |
| --- | --- | --- |
| Public data/workbook profile | Profile stage | Production |
| Tabular IR and operation ledger | Plan stage | Production |
| DB-style join/cardinality optimizer | Plan stage | Production |
| Ordered schema and column liveness | Plan stage | Production |
| pandas/DuckDB/openpyxl router | Plan stage | Production |
| Step-by-step code generation | Execute stage | Production, risk routed |
| Join payload and lifecycle validation | Validate stage | Production |
| Formula/resource/sheet preservation | Validate stage | Production |
| Reflection and correctness refiner | Repair stage | Production, public evidence only |
| Dual candidate selection | Internal execution | Experimental and evidence gated |
| Script replay checkpoints | Benchmark tooling | Excluded from production default |
| Legacy semantic finalizer | Removed | Forbidden |
| Task-shaped hygiene patches | Removed | Forbidden |

## Repository Boundaries

```text
v2/             stable product-facing workflow API
runtime/        compatibility facade
memory/         inspectable lessons and reusable skills
internal/       implementation modules, free to evolve
bench/          datasets, scorers, manifests, and cycle tooling
docs/           architecture plus dated experiment evidence
runs/           generated trajectories; ignored by Git
```

New product integrations should depend on `v2/`. New benchmark adapters belong
under `internal/bench` and must not be imported by runtime modules.

## Extension Checklist

Before promoting a new capability:

1. Define the public evidence that triggers it.
2. State which semantic fields it may and may not change.
3. Add deterministic unit tests with neutral table/column names.
4. Run affected failure buckets and previously correct controls.
5. Run clean full benchmarks with replay off and `contract_only` finalization.
6. Record exact-gold changes separately from runtime acceptance.
