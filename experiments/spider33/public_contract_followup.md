# Public contract retrieval: offline evidence and next gate

## What is verified

The current fixed-cohort measurement remains frozen. This prototype is not part of
its model inputs, so its results must not be attributed to the retrieval prototype.

`public_contract_retrieval.py` ranks public model names and descriptions against
the original task with deterministic lexical scoring. It reads no scorer metadata,
generates no SQL, and invokes no model. It has a fixed six-description / 6000
serialized-character budget; source SHA-256 values preserve provenance. Disabled
declarations are excluded, but an existing implementation is not automatically
excluded: a task can require repairing it.

The public-only audit processed the same 62 task identities. Sixty have lexical
matches; the largest packet is 5179 characters. This is retrieval coverage, not
answer accuracy. Six retrieval tests plus five diagnostic tests pass.

On the observed Asana failure, both missing final tables are publicly documented
in the latter part of a YAML file. The generic retriever ranks their descriptions
first and second in a 3252-character packet. The earlier per-file prefix preview
cannot include their full descriptions. This establishes a context-discovery gap,
not that the context gap alone caused the wrong submission.

## Why this targets a different failure

The current candidate generator compares SQL implementations for one selected
model. If the outer planner selected an intermediate model instead of the requested
final deliverables, successful SQL and a successful dbt build cannot recover the
missing outputs. Increasing local candidate count does not resolve that mismatch.

As a future opt-in experiment, replace part of the prefix-preview budget with
task-relevant public descriptions; do not append an unbounded document dump. Keep
all original files accessible and report unparsed/truncated context. Retrieval
must never declare every mentioned model mandatory: public declarations can be
optional, unrelated, disabled, or intermediate.

## Generic completion-contract design, not yet implemented

An explicit deliverable ledger could be emitted with an existing planner action,
rather than an additional model request. Each proposed final output needs a public
source path and a supporting requirement quote. The ledger distinguishes final
deliverables from dependencies and records uncertainty rather than guessing.

Before finish, compare the accepted final-output plan with actually materialized
relations and the last successful validation. Missing planned outputs can produce
specific tool feedback within the same shared 20-request budget. Do not infer the
plan from gold table names, require all YAML models, silently edit SQL, or create
additional grace calls. An ambiguous relationship between the user request and a
model should remain advisory, not a hard rejection of an otherwise valid answer.

This separates three questions: did SQL execute, did data validation pass, and did
the artifact satisfy the original output scope? Current finish validation strongly
checks the first two but permits one edited intermediate to satisfy completion.

## Evaluation gate

Do not modify the running frozen source or connector. First finish or reach the
existing observed-spend dispatch guard; preserve valid outcomes and failed usage.
Then consider a small symmetric pilot under a separately frozen context policy,
same source/step limit, no extra grace and no best-of history union. Include a
known output-scope failure and an already-correct task to detect regressions.

Only if a real pilot demonstrates complete deliverables and unchanged budget
accounting should retrieval/completion checks be integrated into a subsequent
full measurement. Offline retrieval coverage and unit tests do not verify the
33% official-score objective.
