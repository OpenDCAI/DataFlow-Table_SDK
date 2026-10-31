# BIRD-Interact Full300 Reference Self-Check

## Completed Readout

Finished at 2026-10-28 01:29:17 Hong Kong time. All300 reference cases were
checked exactly once in this run; this is not an agent benchmark score.

| Check | Result |
| --- | ---: |
| Real model calls | 0 |
| P1 reference self-match | 287/300 |
| P2 reference self-match | 259/287 attempted |
| P2 not reached after failed P1 | 13 |
| Both phases self-matched | 259/300 |
| Cases with a rejected reference phase | 41 |
| Explicit reference SQL syntax errors | 4 |
| Other explicit reference SQL execution errors | 13 |
| Generic official mismatch, cause unresolved | 24 |
| Oracle runtime / cleanup errors | 0 / 0 |

An independent PostgreSQL metadata query after completion found no remaining
database under the exact oracle namespace `or2b0e50b89a`. No base database or
formal evaluation task database was removed.

The complete, immutable-input report is
`runs/bird_interact_20261027/full300_readouts/oracle_complete_20261028_0129/report.json`.
It retains phase-level response messages, separate unattempted phases and
input snapshot hashes. These41 cases are not all established data defects:
generic comparator rejection can involve empty results, stateful grading or
other unresolved behavior. Do not automatically exclude all41 or claim a
259-task revised benchmark. Passing a self-match also does not establish that
the SQL correctly implements the natural-language intent.

The formal old/new comparison continues without source or scoring changes.
At the 01:30 snapshot it had scanned48 distinct backend-task identities, with
22 valid control outcomes and21 valid current outcomes. The20 common-valid
pairs had P1=6 for both versions; P2 was4 for control and5 for current. This
single extra P2 success is preliminary, not a demonstrated overall gain.
The observed v4 account deduction was USD7.375224, with USD140.172474 remaining
at the latest balance snapshot. This is account movement, including the
previously documented overlapping diagnostics, not a request-level invoice.

Verification:276 tests and four subtests passed in
`runs/bird_interact_20261027/full300_readouts/regression_oracle_reporting_20261028.xml`.
Independent formal reporting verified all140 preparation files and14 audited
runtime files unchanged. No valid wrong outcome was replaced by a retry.

## Scope

The original fixed300 old/current Our comparison remains active under its
previous source snapshots, model, 20-agent-call cap, finite infrastructure
retry allowances and account guards. This self-check does not revise that
comparison, replace a solver answer, retry a valid wrong outcome or contribute
any additional solved task to either arm.

`experiments/bird_interact/check_full300_oracle.py` tests the restored scoring
environment with the published reference SQL. It calls the same official
database endpoint functions as the evaluation service, but in a separate Linux
child process and fresh task databases for each case. No solver is constructed,
no user simulation is requested and the shared model entry point is replaced
by a hard failure. Real credentials are not loaded by the script. All reference
input stays outside the solver context.

The full check is sequential to avoid adding substantial PostgreSQL pressure
to the two live evaluation workers. Each child has a 240-second watchdog.
Only its prevalidated, short task/snapshot database names may be cleaned up.
An abnormal child exit triggers cleanup, not a second scoring attempt. A
cleanup failure, attempted model access or three consecutive runtime errors
stops the self-check for inspection.

Evidence:

- `runs/bird_interact_20261027/full300_oracle_smoke_20261028_r1/`: two-case
  startup check, both phases passed on both cases, zero model calls.
- `runs/bird_interact_20261027/full300_oracle_20261028_r1/`: fixed300 check,
  with a hashed plan, per-case logs and records, progress and final report.
- `runs/bird_interact_20261027/full300_readouts/regression_oracle_20261028.xml`:
  274 tests and four subtests passed, with no paid model requests.

The startup check is not a validation of all300. A reference self-match failure
is also not automatically an agent error or proof that the entire database
restoration failed. The exact official phase response must be inspected.

## Traced Comparator Findings

The24 initially generic mismatches were replayed once with passthrough
execution/comparator wrappers and Python exception tracing in independent
Linux children. All24 completed without runtime or cleanup errors and without
model calls. The unchanged official scorer and input SQL were used. Trace
output is `runs/bird_interact_20261027/oracle_mismatch_trace_20261028_r1/`.

| Finding in this replay | Cases |
| --- | ---: |
| Comparator normalization damages `DISTINCT ON` or `IS DISTINCT FROM` | 11 |
| Hardcoded original database name initializes an unnecessary missing-base pool despite an existing isolated connection | 2 |
| Custom test references missing `fans_bak` | 1 |
| Custom test references undefined `execute_query` | 1 |
| Two successfully executed empty query results rejected by the existing comparator policy | 6 |
| Other custom assertion rejection | 2 |
| Original rejection not reproduced (`archeology_M_1`) | 1 |

The11 normalization cases are a specific evaluator defect, not model syntax
errors: the original helper deletes every space-delimited `DISTINCT`, turning
`SELECT DISTINCT ON (...)` into `SELECT ON (...)`, or `IS DISTINCT FROM` into
`IS FROM`. These errors occur inside the comparator, after its initial
executability check, and are hidden by the generic mismatch response.

The missing-base connection cases are `cross_db_M_1` and `cross_db_M_5`.
Their custom tests supply the live per-task connection but also hardcode
`cross_db`. The helper initializes a pool for that name before using the
provided connection. Only the restored template and task clones are present;
the unnecessary pool connection fails. The query should retain the supplied
connection, not be redirected to a shared original database.

`archeology_M_1` failed in the first reference run, passed in this tracing
replay, then failed again in the compatibility replay below. Its tests include
an unsorted `pg_indexes` result accessed by fixed row positions and an immediate
`last_analyze` check. These are concrete nondeterminism risks, not an established
causal diagnosis of which assertion caused the first rejection. The passing
replay is not selected as a replacement score.

## Independent Compatibility Validation

`experiments/bird_interact/oracle_scorer_compat.py` implements two opt-in
diagnostic corrections only:

- Tokenize PostgreSQL SQL so operator `DISTINCT ON` and `IS [NOT] DISTINCT FROM`
  are preserved; retain the existing policy of removing ordinary `SELECT
  DISTINCT` / aggregate `DISTINCT`. Do not modify quoted literals or identifiers.
- Resolve the pool database name from an explicitly supplied connection. Keep
  the exact SQL and the same connection; do not query or create a shared base DB.

It does not alter reference SQL, custom assertions, empty-result policy,
output rows, either agent algorithm, prompts, budgets or the live formal scorer.
This is a disclosed scorer-compatibility diagnostic, not an unchanged official
score and not a claim of better agent reasoning.

The24 reference cases were checked under that compatibility implementation,
plus all3 potentially affected P1 submissions from the first-valid formal
records available at the audit snapshot. Results:

- Thirteen reference cases recovered at least one previously rejected phase.
- Eleven now passed both reference phases; two recovered P1 but encountered a
  further P2 rejection. The previously unstable case did not remain passing.
- All3 unchanged saved agent SQL submissions still failed P1. No agent correct
  count increased, and no valid wrong result was overwritten or retried.
- No real model calls, runtime errors, source-data edits or formal result edits.

These counts describe selected diagnostic cases, not full300 accuracy. The
original diagnostic implementation is retained under
`scorer_compat_validation_20261028_r1/implementation_snapshot/` before adding
the full-reference regression mode. Input and source hashes remain inspectable.

A complete fixed300 compatibility regression has finished separately at
`runs/bird_interact_20261027/scorer_compat_full300_20261028_r1/`.
Its baseline is the original full300 reference run and it contains no model
answers. P1 self-matches increased from287 to294 and P2 from259 to271;
every previously passing phase remained passing. There were zero model
requests, runtime errors or cleanup errors. These are reference self-check
counts, NOT agent accuracy. The additional P2 pass on the previously unstable
`archeology_M_1` cannot be attributed to the correction without further evidence.
The closed regression gate is
`runs/bird_interact_20261027/full300_readouts/scorer_compat_regression_complete_20261028.json`.
It explicitly does not authorize automatic live deployment: historical
submission/feedback equivalence still needs checking at the deployment boundary.

The compatibility module was deployed to both arms on October28 at10:40 HKT,
after the full reference regression and historical feedback equivalence gate.
All41 potentially affected closed trajectories had identical submission
feedback;69 other closed trajectories were classified as unaffected at the
final boundary. The two in-flight tasks were drained, not canceled, and their
original records were imported unchanged. Raw grades and scorer identities
remain preserved. The receipt is
`full300_paired_20261027_v4/runtime_revisions/scorer_compat_r1/scorer_commit.json`.
This is a common scorer compatibility correction, not an algorithmic gain.

The previous maintenance was interrupted before activation: no formal work
continued between the02:35 drained records and the10:40 restart. The old
progress file still said running and was stale. Restart exposed a separate
local transport issue: WSL no longer had the configured eth3 device. Four
attempts failed locally during simulator setup and triggered the existing
infrastructure circuit; their model receipts and costs remain recorded.
An unprivileged, process-local eth2 account-host GET then returned HTTP200
without a model call. Both drained services were restarted with eth2 at10:47;
source algorithms, prompts, scoring implementation, budgets and finite retry
limits were not reset. Evidence is in
`full300_paired_20261027_v4/runtime_revisions/network_eth2_20261028_1045`.
The first recovered whole task, control52/cross_db_5/attempt-02, completed
at10:50 with a valid wrong outcome (P1/P2 false),180.83 seconds and10/10
closed agent/simulator requests, all with known usage and no HTTP errors.
It was retained rather than retried. At10:52 the independent report verified
140 frozen preparation files and15 runtime files,112 valid outcomes and55
common-valid pairs. On those pairs P1 was10/55 versus12/55 and P2 was7/55
versus11/55 (control versus current); these are partial, not final results.

The combined offline regression passed293 tests and four subtests:
`runs/bird_interact_20261027/full300_readouts/regression_scorer_compat_20261028.xml`.
This includes connection passthrough, PostgreSQL operator/literal preservation,
original ordinary-DISTINCT behavior, first-valid-only candidate selection and
unchanged formal runtime/accounting tests. It is not a substitute for the
separate full300 PostgreSQL reference execution.

## Confirmed Input Defects

The following observations are from reference-only submissions, not candidate
selection or guessed explanations for a solver failure:

| Task | Phase | Observation |
| --- | --- | --- |
| alien_8 | P2 | Reference contains an uncommented English sentence beginning `either an NTM category`; PostgreSQL reports a syntax error at `either`. |
| archeology_5 | P2 | Reference starts with `//*` rather than a valid SQL comment; PostgreSQL reports a syntax error at `/`. |
| archeology_7 | P1 | Submitting the unchanged reference reports a syntax error near `FROM`. P2 is not reached. |
| archeology_M_1 | P2 | Unchanged reference receives the official generic mismatch message. Cause not established by that message alone. |

This table is an early subset, not a final count. Consult the completed report
and per-case records for all300. Original reference bytes and official scorer
are not patched. No task is silently removed from the fixed300 denominator.
Any future filtered sensitivity analysis must disclose its independent
reference-only exclusion rule and also retain the original full-set result.

## Separate Unresolved Metric Grounding

The completed current/archeology_1 trajectory is a real normal execution,
not a timeout: 10 agent model requests, 14 total agent/simulator requests,
known usage, zero HTTP errors, and two rejected SQL submissions. After the
user simulator names Scan Quality Score, the agent asks another clarification.
Neither response gives the precise formula; its submitted expression uses a
guessed density/resolution/coverage/noise formula. Crucially, the task's
`knowledge_ambiguity` explicitly sets `deleted_knowledge=3`. The unchanged
official `_filter_knowledge` removes SQS from this task's visible knowledge.
The unfiltered source file contains the formula, but that does not mean the
solver is allowed to retrieve it. An earlier interpretation that this was
simply a failure to read an available SQS definition was incorrect and has
been withdrawn. A future grounding improvement must respect task visibility;
injecting unfiltered knowledge would leak intentionally withheld information.

However, that does not establish a causal improvement in official accuracy:
the unfiltered knowledge file and hidden reference also disagree. The former defines
`SRI = log_ratio * 5` and uses `(10 / SRI)^1.5`; the reference expression uses
`(10 / log_ratio * 5)^1.5`. Before considering the other factors, their base
values differ by 25 and their powered values by 125. The public SQS also uses
SCE, whereas the reference substitutes the raw coverage percentage. Therefore
an implementation faithful to that unfiltered formula is not guaranteed to match
the reference. This discrepancy is not permission to give reference SQL or
reference-specific constants to the agent.

Relevant evidence is the public `archeology_kb.jsonl`, the immutable restored
scoring input, and
`full300_paired_20261027_v4/trials/current/archeology_1/attempt-01/record.json`.
The two evaluated algorithms remain frozen. The supported observation is
unresolved clarification followed by an unsupported formula, not proof that
extra knowledge retrieval would have solved this task. A future generic
metric-grounding change would need a separately declared validation, not a
replacement of this valid wrong record.
