# Native Execution and Quota Guard: Evidence and Experiment Boundary

## Reproduced Failure

The preceding CPU-recovery diagnostic did not end because a ninth model request
timed out. It has **eight starts, eight known-usage HTTP200 receipts and no
unmatched request**. A quota GET connection timeout then caused the supervisor
to terminate the still-running task. The raw report is preserved, including its
stale `running` job field; an independent terminal audit records the actual
eight completed calls and an unstarted candidate arm.

The last saved model response contains a cross product between daily review
groups and listings/hosts. Two bounded, read-only upstream counts establish
10,005 groups and 17,499 entity combinations, hence **175,077,495 output rows**.
The query optimizer estimated only 2,099 rows at the root; that estimate is not
a sound hard execution gate. No reference answer was used for this diagnosis.
There is no original process-stack sample or proof of OOM, so the entire local
delay is not attributed to a specific execution operator.

The predecessor's last verified account movement was USD0.070704. Its closing
GET failed; the next diagnostic later opened at the same USD148.407546 balance.
This is useful reconciliation evidence, not an itemized invoice.

## General Product Primitive

`src/tableflow/extraction/core/execution_budget.py` adds an explicit scoped
`native_execution_budget` for synchronous native DuckDB execution. The hybrid
fast path propagates its context through `asyncio.to_thread`.

- With no caller budget, execution still uses the original unrestricted `.df()`
  path. There is no new hidden default row or token cap.
- When enabled, results are fetched in vector-sized DataFrame chunks. Row or
  DataFrame-byte excess raises `NativeExecutionBudgetExceeded`; a partial table
  is never returned as a successful answer.
- An optional local SQL timer interrupts execution. Nested scopes and failures
  restore the caller's prior budget.
- The error asks the agent to recheck joins/grain, not add an arbitrary LIMIT.
  An existing two-turn generation mode was tested receiving that real error
  and returning a corrected small result. The default one-turn fast path was
  not silently changed to two turns.

This bounds returned DataFrame materialization, not every possible memory
allocation in a database operator or giant individual scalar value. It is not
a claim that a streaming artifact-export interface has been implemented.

The real 175-million-row candidate was replayed with a 1,000,000-row,
512-MiB-DataFrame and 90-second-SQL budget. It raised the row-budget error after
**3.25 seconds** without delivering a partial result. No model calls or official
rescoring were involved.

## Quota Read Recovery

Read-only accounting now has an opt-in bounded recovery path. On a transient
quota GET failure, it pauses **new model dispatch**, preserves local work while
backing off, and retries only the quota read after 60 and 120 seconds. A fresh
balance is checked against the original spend/reserve guard before resuming.
Authentication errors do not retry. Persistent failure keeps dispatch paused
and terminates with an explicit accounting-unavailable outcome.

The accounted CPU retry layer checks the pause before each real dispatch,
including retries. It never gives an additional shared20 slot. The old strict
policy remains the default for configurations that do not enable these options.
Supervisor interruptions now write a terminal interruption state instead of
leaving a live-looking job record.

## New Matched Diagnostic

Run: `runs/spider33_20261027/airbnb_guarded_contract_pair_r1`.

Both arms share the same product source, inputs, official scorer, shared20
budget, CPU backoff and native execution budget. The **only arm difference** is
compatible public-metadata-fragment resolution. The local SQL budget is an
explicit resource policy for this experiment, not a benchmark requirement or a
90-second model/task deadline. Model requests retain their 600-second transport
protection and the infrastructure watchdog remains 1,800 seconds.

The plan permits 40 actual requests total, including errors, and stops new
dispatch at observed USD2 account movement, subject to in-flight overshoot. It
does not retry whole tasks, expand the task set, replace a valid old prediction,
or merge this diagnostic into the fixed62 score. Both fresh offline preflights
and runtime locks passed before paid launch; the relevant regression suite
passed 63 tests.

The measured whole-cohort Spider result remains **20/62 (32.3%)** until an actual
new fixed-cohort evaluation demonstrates otherwise. The BIRD-SQL paired result
remains 16/31 for both versions. This document describes a reliability repair
and a hypothesis test, not a newly established accuracy gain.
