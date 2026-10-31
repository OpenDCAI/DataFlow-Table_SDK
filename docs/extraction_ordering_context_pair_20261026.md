# Same-Input Ordering Context: Positive Mechanism Pair

## Outcome

A new full-workflow F1 diagnostic passed the official Spider2-DBT matcher with
the ordering-context variant; its otherwise matched calculation-context control
did not pass. This is a **single-task mechanism result**, not a new 62-task score.
The previously closed cohort remains 18/62 (29.0%) until an independent fixed
cohort validation has completed.

| Full-workflow arm | Submitted | Official task score | Actual model requests | Input tokens | Output tokens | Elapsed |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Calculation context only | 1 | 0 | 9 | 144,031 | 2,403 | 230.28 s |
| Calculation + same-input ordering examples | 1 | 1 | 9 | 140,495 | 2,336 | 195.09 s |

Both arms use the same model, original public project, real ExtractionEntry,
logical inputs, contract-first generation, supplied-upstream materialization,
20-call shared cap, zero grace and unchanged official scorer. The sole planned
axis is the additional ordering-example selection. No generated historic SQL,
hidden answer or reference result is supplied to generation.

All 18 requests have unique matched start and terminal receipts, known usage,
no HTTP errors and no step-limit violation. Observed account movement for the
pair was $0.209370; the closing balance receipt was $169.583264. The lower time
and tokens in one pair are observations, not a general speed or cost theorem.

## Why This Differs From the Previous Attempt

The preceding calculation-definition experiment corrected source choices for
the aggregate model but both arms still scored zero. The generated ranking
models used ROW_NUMBER, which assigns different ranks to equal metric values.
The original supplied project already contains ranking SQL over the identical
upstream result, using RANK. That example was omitted by the prior retriever's
minimum-three-shared-output rule: a small ranking table shares its rank and
entity fields but has a different measure.

The new generic retriever checks:

- A public request for ranking, rather than a task ID or dataset name.
- Exact physical input-lineage agreement with the supplied example.
- A visible RANK/DENSE_RANK/ROW_NUMBER window with an exposed common output alias
  and another shared entity output field.
- No unsupported template or ambiguous duplicate source identity.
- Abstention if eligible supplied examples disagree on the ranking convention.
- At most one complete example within 1,800 characters, without SQL truncation.

The adapter takes a snapshot of caller-provided SQL before generation. It does
not turn later generated target files into examples. It supplies evidence to
the normal model call, not a hard-coded SQL rewrite or another judge call.

In the real public project replay, the same initial `most_wins` definition was
selected for the three missing ranking models; each selected packet is 731
characters. The full aggregate definition still uses the existing bounded
calculation route. No ranking example is forced on that aggregate model.

The winning generated ranking queries used RANK with the requested metric;
the control used ROW_NUMBER. All four model outputs were regenerated inside
each fresh project workspace before official whole-task grading.

## Validation Scope and Next Run

Tests include unrelated relations, unknown templates, conflicting tie policies,
source scopes, budgets and the real ExtractionEntry receiving only advisory
examples. The feature remains opt-in, rather than changing every SDK call.
Neither this test nor its saved candidate is merged into a historical run.

A new fixed62 run is being prepared with four workers and the same shared20
budget. Each task must pass an offline runtime/entry/scorer preflight before
its first model call. The cohort and all original public inputs remain fixed;
preflight failures remain in the denominator as unscored. The spending policy
is a $20 observed stop-dispatch and $50 reserve under the active user's standing
instruction, not a reset of an earlier exhausted one-shot grant.

Two batch-entry problems were caught before any model dispatch: an outdated
all-only argument check and constructor imports occurring before frozen-source
activation. Both are infrastructure fixes, not changes to candidate answers.
Fresh-process source-isolation and actual CLI queue smoke gates now cover them.

## Evidence

- `runs/spider33_20261026/f1001_ordering_context_pair_r1/paid_execution/report.json`.
- `terminal_accounting_audit.json` and per-arm saved requests/SQL/submission DBs
  in that run directory.
- `runs/bird_sql_20261026/closed_diagnostic_spending.json`: three closed windows,
  109 requests/receipts and $0.939788 observed account movement. Two BIRD request
  errors have unknown token usage; missing usage is not zero cost.
- `src/tableflow/extraction/core/context_retrieval.py`: reusable retrieval logic.
- `experiments/spider33/worklist_calculation_context.py`: opt-in caller adapter.
- `experiments/spider33/ordering_validation.py`: independently frozen next run.
