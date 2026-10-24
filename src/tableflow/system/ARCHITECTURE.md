# DataFlow System Architecture

Multi-module data-analysis orchestration: a thin LLM router composes four
specialist modules (extraction, processing, analysis, visualization) over a
typed artifact bus with boundary verification.

## Design drivers (measured)

All design decisions below are backed by failures measured on the DataSpace
end-to-end benchmark (60 scored table-delivery tasks):

| Failure archetype (measured case) | Design response |
|---|---|
| Router hand-writes solutions for 65% of tasks; combo paths at 0% (main-v3) | PLAN FIRST protocol; module-strength executor assignment |
| Blanket module-first flips 12 solvable tasks into lossy chains (main-v4) | Plan is per-task and revocable; chains justified per subtask |
| Wrong-universe extract "verified" by every downstream stage (task_33: 989/12962) | Publish-time coverage check; SUSPECT verdicts in summaries |
| Correct chain answer overwritten by a self-check re-parse (task_337) | Auditor-role self-check: report, never re-derive |
| Error text shipped as data during gateway outages (5 tasks, main-v4 tail) | Junk-cell boundary check + fail-fast quota guard |
| Shape errors (extra/missing columns, missing aggregation) reach grading | Delivery contract check (hard at \|Δcol\| ≥ 2, soft at ±1) |

## Layers

```
┌────────────────────────────────────────────────────────────┐
│ DataFlowSystem (system.py)                                  │
│   run / run_async / run_batch — public entry; attaches      │
│   delivery_verification to every result                     │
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
│   Module boundary adapters: verbatim-question injection,    │
│   document-knowledge passthrough, artifact publication.     │
│   The boundary is lossy by default; these adapters are the   │
│   measured fix for paraphrase-induced semantic loss.        │
├────────────────────────────────────────────────────────────┤
│ Artifact bus (artifacts.py)  ── single source of truth      │
│   Artifact = kind · path · schema · provenance ·            │
│   verification(status, issues)                              │
│   Deterministic boundary checks at publish time: junk cells,│
│   ragged rows, coverage vs source population, NULL padding  │
├────────────────────────────────────────────────────────────┤
│ Delivery verification (verification.py)                     │
│   delivery_report(path, contract?) → hard_issues / soft_    │
│   notes / status. Deliberately one notch looser than any    │
│   grader; ±1 column questions are soft, |Δ| ≥ 2 are hard.   │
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

Three enforcement points, all cheaper than the failure they prevent:

1. **Publish time** (deterministic, no LLM): every table artifact is
   checked at the boundary. The verdict (VERIFIED/SUSPECT) is visible in
   the stage summary before anything is built on top of the artifact.
2. **Delivery time** (deterministic): `delivery_report` compares the final
   table against the question's contract (columns, granularity) and the
   artifact-level checks.
3. **Content audit** (LLM, auditor-role): a resumed-session round that must
   run code and show EVIDENCE; it reports issues and is forbidden from
   re-deriving the answer (measured: auditors that rewrite cause more
   regressions than they fix). Reported issues route through a repair
   round on the same session (resume economics: −80% input cost vs fresh).

Calibration rule: every check must be strictly looser than the downstream
grader. A verifier that rejects correct answers is worse than no verifier.

## Evaluation hooks (auditable routing)

`result.plan` (the decomposition the router actually followed),
`result.routing` (every artifact with provenance and verdict), and
`result.delivery_verification` ship with every run — routing statistics
are computed from results, not reconstructed from transcripts.

## Module boundaries and dependency direction

- `system/*` depends only on `tableflow/core/*` (config, naming, file
  types) — never on the four business modules at import time (stages
  import module Entries lazily inside runners).
- The four business modules stay independently usable via their own
  Entries; the system layer only composes them.
- Evaluation harnesses depend on the public entry (`DataFlowSystem`) only.
