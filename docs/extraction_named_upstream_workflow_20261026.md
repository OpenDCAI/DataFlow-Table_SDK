# Named upstream workflow: complete-flow diagnostics

## Implementation

Contract-first generation can now pass explicit upstream names to the existing
logical-input preparer without fabricating a downstream SQL draft. The public
adapter, constructor and CLI accept this opt-in combination. SQL proposals keep
their former interface; conflicting name/proposal plans are rejected. Invalid,
missing or ambiguous names fall back explicitly, without an extra model call.

The product logical-input parser/compiler now retains SEMI/ANTI right operands
as dependencies, including during portable CTE expansion. They were previously
omitted by SQLGlot's `selected_sources` view. Tests verify membership, duplicates,
NULLs, source preservation, and execution of portable queries.

An experimental worklist adapter can run the caller's complete public ancestor
closure through the original DBT engine before normal ExtractionEntry generation.
It checks fresh parse/run invocation receipts, excludes every missing target,
requires successful direct inputs, checks original relation schemas and complete
multisets, and restores the original database on a failed/partial preparation.
Initial provided-result snapshots are still taken before these derived inputs.
The normal 20 shared actual model requests, no grace, and unmodified official
scorer remain in force. This adapter is not a new product default.

Formal preflight now constructs the same configured generator as the paid path,
with HTTP blocked. The previous smoke tests exercised internal methods but missed
a constructor-level policy conflict. The first launch attempt stopped before any
model request; its zero-call/zero-observed-spend record is retained. The repaired
revision uses a fresh directory rather than overwriting that evidence.

## Complete-Flow Results

Both tests start from original public projects; no hand-prepared input database,
historical target answer, golden SQL, or previous successful output is supplied.
These are selected known-failure diagnostics, not a new fixed-cohort estimate.

| Task | Delivered | Official correct | Actual calls / terminal receipts | Supervisor task wall time | Observed account movement |
| --- | ---: | ---: | --- | ---: | ---: |
| Airport001 | 1 | 1 | 9 / 9 | 192.656 s | USD0.100118 |
| F1001 | 1 | 0 | 9 / 9 | 145.500 s | USD0.101840 |

Airport's public ancestors were automatically prepared; its two targets used
the real Entry and generated 40 distance rows and seven arrival-summary rows.
F1's multi-target upstream set is incomplete because some prerequisites are
themselves missing targets, so the DBT prebuild abstained. Normal scoped logical
generation still produced all four targets, but did not solve the task.

All 18 requests have HTTP200 terminal receipts and known usage. Combined usage
is 263,235 input, 5,563 output and 43,296 cached-input tokens. Account movement
totals USD0.201958 across non-overlapping windows; these observations are not a
provider invoice. The latest cached account observation is USD170.523052.
No HTTP-error retry, paid task retry, or automatic cohort expansion occurred.

## F1 Failure Evidence

No reference answers were read for this analysis. The supplied public sibling
implementations use `results.grid=1` for poles and `position_order` for finish
bins. The new generated target instead used `qualifying.position=1` and
`results.position`. On the original public data:

- Grid-based pole rows: 1,128; matched qualifying-position-based rows: 486.
- `position` is absent for 10,932 / 26,599 result rows; `position_order` covers all.
- Qualifying driver/race keys have zero duplicate groups, so the simple duplicate
  join hypothesis is not supported here.
- The actual status strings match the generated lowercase predicates; a proposed
  status-case mismatch was checked and rejected rather than patched speculatively.

These are concrete semantic differences, not proof that changing one expression
would make the entire official task pass. No task-specific SQL rewrite was made.
The next justified experiment is bounded retrieval of caller-provided related
metric definitions, not repeated blind generations or a hardcoded F1 rule.

## Coverage And Transfer

The named-input offline audit inspected the locked fixed cohort without models
or scorer labels: eight model plans across six tasks were preparable, 15 plans
unsupported, and 49 tasks lacked a complete existing declared-input set. The
preparable plans referenced physical inputs; this is not eight newly solved tasks.
Macro-rich inputs still require their actual DBT execution environment. Offline
App Reporting and Flicks probes failed original-project parse before paid calls.

Current-source saved-SQL replay remains 52/60 with zero regressions. The latest
constructor/Entry/preflight selection passed 30 tests; BIRD interaction, SQL
scope, native execution and logical-input selection passed 244 tests. These sets
overlap and must not be added together. They are not fresh BIRD/HDR accuracy.

The formal closed result remains 18 confirmed / 62, seven unscored. The two
Airport diagnostics are the same selected task, not two additional cohort passes.
The 33% target is not established and no new aggregate score is asserted.

## Evidence

- `runs/spider33_20261026/airport001_materialized_workflow_r2/paid_execution/report.json`: zero-call constructor stop.
- `runs/spider33_20261026/airport001_materialized_workflow_r3/`: full successful workflow, frozen code, source proof and all calls.
- `runs/spider33_20261026/f1001_materialized_workflow_r3/`: full incorrect workflow, frozen code, source proof and all calls.
- `runs/spider33_20261026/f1_public_metric_counterexamples_r1.json`: source-only counterexamples and hashes.
- `runs/spider33_20261026/named_public_input_feasibility_r1/report.json`: fixed-cohort input feasibility.
- `runs/spider33_20261026/named_input_lightweight_replay_r1.json`: saved SQL replay.
