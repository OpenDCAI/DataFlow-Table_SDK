# DataFlow System Architecture

Multi-module data-analysis orchestration: a thin LLM router composes four
specialist modules (extraction, processing, analysis, visualization) over a
typed artifact bus with boundary verification.

## Design drivers

| Failure mode | Design response |
|---|---|
| The router duplicates work that a specialized stage can do | Assign an executor to each subtask in the router plan. |
| Unnecessary stage handoffs lose details from the request | Choose stages per task and revise the plan as evidence changes. |
| An extraction silently drops much of the input population | Report coverage concerns in the artifact summary when a source row count is available. |
| An execution error is written into a table | Check preview cells for error text when publishing the artifact. |
| A delivered table has the wrong shape | Report structural issues and check declared columns and granularity when a contract is supplied. |

## Layers

```
┌────────────────────────────────────────────────────────────┐
│ DataFlowSystem (system.py)                                  │
│   run / run_async / run_batch are the public entry points.  │
├────────────────────────────────────────────────────────────┤
│ Router (orchestrator.py + prompts.py)                       │
│   PLAN FIRST: decompose → assign executors by strength →    │
│   execute → revise plan on new evidence. Plan captured in   │
│   result.plan (auditable).                                  │
├────────────────────────────────────────────────────────────┤
│ Stage tool layer (stage_tools.py)                           │
│   MCP wrapping: 600s timeout · 3-attempt circuit breaker ·  │
│   idempotent input-fingerprint cache · TRANSIENT/PERMANENT  │
│   error taxonomy · agent-facing summaries carrying          │
│   preview + semantic risk + boundary verdict                │
├────────────────────────────────────────────────────────────┤
│ Stage runners (stages.py, stage_support.py)                 │
│   Adapters carry the original question, share document      │
│   context, and publish artifacts.                           │
├────────────────────────────────────────────────────────────┤
│ Artifact bus (artifacts.py)  ── single source of truth      │
│   Artifact = kind · path · schema · provenance ·            │
│   verification(status, issues)                              │
│   Deterministic boundary checks at publish time: junk cells,│
│   ragged rows, coverage vs source population, NULL padding  │
├────────────────────────────────────────────────────────────┤
│ Delivery verification (verification.py)                     │
│   delivery_report(path, contract?) returns hard issues,     │
│   soft notes, and a status.                                 │
└────────────────────────────────────────────────────────────┘
```

## Composition model

The four modules are a toolbox, not a pipeline. The plan assigns each
subtask to the executor whose strength fits:

- **run_extraction** — pull rows/tables out of structured sources
  (CSV/SQLite/Parquet) and images.
- **run_processing** — compute the deliverable: transforms, aggregations,
  reshaping, formatting. Own attempt/repair loop internally.
- **run_analysis** — semantic interpretation of heterogeneous content:
  pin down exact criteria/thresholds/definitions that prose documents
  define; conclusions are then materialized by run_processing.
- **run_visualization** — render charts from tabular artifacts.
- **direct (Bash/Read)** — quick looks, document/frame reading.

Products flow over the artifact bus automatically: each stage's output is
published with its schema and provenance, and the next stage receives the
newest artifact without the agent shuttling payloads through prompts.

## Verification model

1. **Publish time.** CSV and TSV table artifacts carry the structural check
   results in their stage summaries.
2. **Delivery time.** `DataFlowSystem` attaches a report when it can verify
   the latest table artifact. Callers can supply an explicit contract to
   `delivery_report` to check the file's shape and granularity.

## Run metadata

`result.plan` records the router's plan when it produced one.
`result.routing` includes the artifacts, their provenance, and verification
status. `result.delivery_verification` contains the delivery report when available.

## Module boundaries and dependency direction

- `system/*` depends only on `tableflow/core/*` (config, naming, file
  types) — never on the four business modules at import time (stages
  import module Entries lazily inside runners).
- The four business modules stay independently usable via their own
  Entries; the system layer only composes them.
