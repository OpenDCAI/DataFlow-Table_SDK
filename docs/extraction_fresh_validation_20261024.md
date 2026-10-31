# Fresh fixed62 validation, 2026-10-24

## Scope and evidence

This is one newly generated fixed62 validation, not the cached-output replay.
The user authorized four workers, at most 20 shared actual HTTP requests per
task, zero grace, no automatic paid task retries, and stopping new dispatch at
an observed USD20 account decrease. In-flight requests may exceed that stopline.

Canonical evidence lives under
`runs/spider33_20261024/provided_validation_r2/`:

- `paid_launch.json`: authorization, credential-free command, and policy.
- `runtime_lock.json`: 203 frozen source/harness files for this validation.
- `fresh_report.json`: timestamped read-only aggregation; not a live dashboard.
- `paid_controller/progress.json`: automatically refreshed queue state.
- `paid_controller/quota_checks.jsonl`: observed account snapshots.
- Per-task `trial/`: summaries, request starts, completion/usage ledgers,
  redacted request captures, generated SQL, and official scoring results.

The model is `claude-sonnet-5`. Native SQL output is capped at 8192 tokens;
module HTTP requests have 180-second protection, project HTTP requests 90
seconds, isolated official scoring 360 seconds, and the infrastructure watchdog
1800 seconds. These are local experimental protections, not benchmark rules.

The whole-database reuse policy is `all_missing`; per-relation reuse is
`initial_snapshot`; candidate generation is off, context is prefix, and inputs
are all available public sources. No historical answers are merged into this run.

The unmodified official matcher supplies correctness. Original-data-only
delivery, relation reuse, and modeled SQL must be reported separately. The
independently measured no-model starting-data baseline is 9/62; copying those
results is pipeline robustness, not new SQL reasoning.

## Final observed results

All 62 authorized tasks terminated at 2026-10-24 14:20 Hong Kong time; the parent
exited with code zero, with zero active workers and no automatic restart.
There are 59 valid outcomes and three unscored transport failures. Queue
completion does not mean all 62 tasks received a valid score.

| Metric | Observed result |
| --- | --- |
| Officially correct | 17 |
| Confirmed correct / fixed62 | 17/62 = 27.4% (conservative lower bound) |
| Valid-outcome subset only | 17/59 = 28.8% (not full-cohort accuracy) |
| Submitted candidates | 56: 17 correct, 39 incorrect |
| Valid agent non-submissions | 3 |
| Unscored transport failures | 3; no paid retries |
| Actual HTTP requests | 884 starts, 884 terminal, zero unfinished |
| Requests with unknown usage | 3; preserved, not treated as zero-cost |
| Reported input / output tokens | 14,569,551 / 653,324 |
| Reported cached input tokens | 551,411; a subset, not additional input |
| Final observed account decrease | USD16.084458 |
| Final observed account availability | USD194.984382 |
| Whole queue wall time | 92.41 minutes, including local preflight/scoring |
| Agent time mean / P50 / P90 | 290.62 / 235.85 / 547.38 seconds |

Agent time uses all 62 task records, excludes separate preflight/scoring, and
includes zero-model routes; P50/P90 use linear interpolation. It is not a pure
model latency. The longest agent record was 1357.36 seconds.

Delivery mechanisms were: whole-input reuse 6/6 correct; relation-only reuse
2/2 correct (still using project-model requests); modeled SQL 9/50 valid
outcomes correct, with one additional unscored modeled task. One modeled-SQL
success also passes with the original database. All nine no-model-baseline
successes were retained; eight further tasks passed. These mechanism counts
are not interchangeable with incremental SQL reasoning improvement.

All per-task HTTP budgets, 203 runtime hashes, and 62 preflight proofs passed
the final integrity checks. The USD20 stopline was not reached. Final account
reconciliation was observed at 14:20:48; this is account movement, not a verified
per-request invoice. Any charges for the three usage-unknown requests fall in
the same observation window; the local ledger cannot isolate those amounts
and does not justify assigning them zero cost.

The cached replay was 21/62; this fresh run did not reproduce it. Five archived
successes became valid failures (Activity, Greenhouse, Lever, Shopify002,
Tickit002), and Google Play002 became unscored. Marketo and Quickbooks003
became correct. Even if all three unknowns were correct, this run would reach
only 20/62 = 32.3%. The 33% target is not achieved; no default promotion,
historical best-of merge, or further paid validation is authorized by this run.

## Observed failures, not causal claims

- `google_play002`, `pendo001`, and `reddit001` received no HTTP response before
  the 90-second project request protection. Their exact ledger error is
  `ReadTimeout`, without an HTTP status or known usage for that request. This
  alone does not locate the fault at the gateway or network. They remain
  unscored and are not automatically retried or labelled model mistakes.
- `activity001` first materialized incorrect SQL, then rewrote SQL without
  another DBT run. Budget-end recovery returned
  `candidate_database_already_changed`, comparing against the initial database
  rather than the last SQL edit. The observed execution chain therefore did
  not materialize the later writes. This recovery function also exists in the
  archived harness; it is not proved to be a newly introduced regression.
- `greenhouse001` spent 15 requests before starting its first module write.
  Subsequent generation/repair used the remaining budget, with three length
  truncations, and did not implement the missing job model. The final full DBT
  build also encountered an upstream `end` parsing error. These are multiple
  observed obstacles, not proof that one alone explains the failed score.
- `lever001` read 15 files, ran the existing project, queried a nonexistent
  column, and reached 20 requests without writing a model SQL file. It was a
  genuine no-delivery agent failure, not a transport error.
- `movie_recomm001` returned SQL containing a title-substring join, followed by
  prolonged local CPU activity before later module progress resumed. Its HTTP
  calls had completed successfully during that interval. This is evidence of
  a separate local execution bottleneck, not gateway waiting. A per-query
  cancellation/feedback mechanism is a possible future test, not enabled here.

Successful changes also occur: `marketo001` completed and verified two models
where the archived run had failed. No score-based routing or historical
best-of selection is performed.

## Limits of the old/new comparison

Public source hashes agree for Activity (239 files), Greenhouse (451), and
Lever (420). However, a stable current runtime lock does not establish that the
archived runtime was identical: the archived snapshot has ten changed existing
product files, thirteen new product files, and five changed harness files among
the seven archived harness entries. The scorer and proxy entries are unchanged.

Compared with archived trial configuration, project HTTP protection changed
from 180 to 90 seconds, and scoring protection from 600 to 360 seconds. The
provided-input mechanisms are new. Shared requests (20), native SQL output
(8192), module timeout (180 seconds), enhanced alignment/role/grain/descriptive
options, zero transport retries, and zero grace are unchanged. None of the
three audited regressions above experienced an HTTP timeout.

Activity's first module source bridge and reconstructed semantic context match
the captured current input. Greenhouse's declared source bridge and dependency
sets match, but the project model proposed a different upstream plan. Old HTTP
request snapshots were not captured, so reconstructed old context is not proof
of byte-identical historical requests. This is a current-version validation,
not an isolated causal ablation of one change or an unseen holdout experiment.

No model/harness edits or extra paid diagnostics were made during monitoring.
Potential repairs require a separate frozen comparison after this run ends.
