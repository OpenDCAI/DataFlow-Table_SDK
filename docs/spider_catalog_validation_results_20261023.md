# Catalog Policy Validation, 2026-10-23

## Conclusion

This measurement did not verify an accuracy improvement or the >=33% target.
It stopped dispatching at the user-approved observed USD20 spending boundary;
already-running jobs finished. Do not promote this configuration on the basis of
this test, merge historical answers, or describe the62-task cohort as complete.
The previously established full-cohort result remains16/62 (25.8%).

Of62 fixed tasks,51 obtained valid outcomes,48 submitted candidates,12 were
officially correct,36 submitted incorrect candidates, and3 did not submit by the
20-request limit. Eleven tasks remain unmeasured:9 were withheld by the budget
guard, and2 were blocked by an offline synthetic-interface gate before any paid
request. Both of those independent offline checks later passed, but no paid
trial followed because the spending boundary had been reached.

## Comparable Results

The comparison below uses exactly the same51 tasks, without best-of selection.
It is a comparison with an earlier frozen enhanced version, not a controlled
single-change ablation. Independent model rollouts and policies differ; no
unique cause or statistical superiority is established.

| Metric | Earlier enhanced version, same51 tasks | Current catalog policy |
| --- | ---: | ---: |
| Officially correct |14/51 (27.5%) |12/51 (23.5%) |
| Submitted candidates |47/51 |48/51 |
| Mean agent latency |372.17s |344.38s |
| Median agent latency |309.49s |344.36s |
| Mean actual model requests |15.39 |15.84 |

Both versions solved10 tasks. Current-only successes werehubspot001 andmarketo001;
earlier-only successes weretickit002,greenhouse001,mrr001 andgoogle_play002.
These are descriptive paired outcomes, not evidence of a causal catalog effect.

## Failure Localization

All51 outcomes were officially scoreable, with no infrastructure or scorer errors.
The3 non-submissions wererecharge002,shopify_holistic_reporting001 andairbnb001.
Nineteen trials used all20 actual requests; exhausting the budget did not imply
non-submission in every case.

Post-hoc inspection of the36 submitted mismatches found:

| Diagnostic pattern | Tasks containing this pattern |
| --- | ---: |
| Output row count differs |19 |
| Same row count, different named-column value bags |17 |
| Missing evaluated output table |5 |
| Named output schema differs |2 |

These categories overlap across tasks/tables and must not be summed. Exact
string bags localize hypotheses; they are not a replacement for the official
tolerance/column-permutation matcher, and do not prove whether the underlying
cause is a join, filter, aggregation or source-selection error. The dominant
observed gap is submitted-answer quality, not merely failure to submit.
No gold-derived feedback was sent to the model.

## Cost And Integrity

| Item | Observed value |
| --- | ---: |
| Account balance before |USD233.728748 |
| Account balance after |USD212.916574 |
| This measurement's observed account deduction |USD20.812174 |
| Requests started/completed |808/808 |
| HTTP errors / unknown usage / unfinished attempts |0/0/0 |
| Provider input tokens |20,899,543 |
| Provider output tokens |889,576 |
| Cached input tokens, included in input |2,459,587 |
| Captured request bodies verified |808 |
| Frozen runtime files verified |72 |
| Runtime drift |0 |

The guard observed USD20.054956 spent and stopped new dispatch. The remaining
in-flight work raised the final deduction to USD20.812174, consistent with the
authorized observational guard rather than a server-enforced hard invoice cap.
Conversion uses the previously observed500000 quota units/USD. This is an
account delta, not an invented per-request price; overlapping historical account
deltas are not added together. No extra balance probe or paid experiment was
launched after the terminal snapshot at2026-10-23 11:01 HKT.

This run used four isolated workers,claude-sonnet-5,20 actual requests shared by
project and module calls,0 grace,0 paid retries,candidateOFF,input_aware context,
logical_catalog inputs,8192 native output protection,180s transport protection,
1800s infrastructure watchdog and600s scoring protection. Frozen product and
generation harness stayed unchanged throughout. A separate one-row dummy probe
was used only to correct the two offline interface checks; actual task inputs
were never truncated. All failure evidence remains retained.

## Evidence

Run root: `runs/spider33_20261022/catalog_cohort_paid_r1`.

- `experiment_manifest.json`, `runtime_lock.json`, `frozen_runtime.zip`: declared
  task set, configuration and immutable generation runtime.
- `cohort/progress.json`, `cohort_exit.json`: original terminal dispatch state;
  `circuit_stopped`,0 active workers,51 completed,2 blocked,9 queued.
- `terminal_audit.json`: complete per-task and request-body integrity audit;
  `complete=false`, `target_verified=false`.
- `offline_error_diagnosis.json`: zero-model post-hoc mismatch localization.
- `pilot_accounting.json`, `cohort/quota_checks.jsonl`: non-additive quota evidence.
- Per-task `trial/summary.json`, request snapshots, attempt starts and usage
  ledgers: full successful/failed attempt evidence. No results were overwritten.

No further paid work, retry, completion of the11 pending tasks, commit or push
has been started. Further work under this experiment is offline analysis only
unless the user explicitly authorizes additional paid evaluation.
