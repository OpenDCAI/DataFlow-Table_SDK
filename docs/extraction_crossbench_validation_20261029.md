# Extraction repair-policy validation, 2026-10-29

## Scope

This is a fresh small-scale validation of the opt-in `adaptive_evidence` repair
policy against `legacy`, using the same current source snapshot and gateway
model label `claude-sonnet-5`. It is not a rerun of the historical frozen 52/60
version. It does not replace the earlier three-model formal evaluations.

No hidden reference answer is sent to generation. No best-of-history answer
selection or automatic paid retry is used. Each job has a shared maximum of
20 actual provider requests. The original cross-benchmark observed-account
stop threshold remains $5; adding BIRD does not reset this window.

## Results

| Evaluation | Common valid pairs | Legacy | Adaptive evidence | Mean task seconds, legacy / adaptive |
| --- | ---: | ---: | ---: | ---: |
| Lightweight HDRBench, exact match | 59 | 49/59 (83.1%) | 48/59 (81.4%) | 11.04 / 11.15 |
| Spider2-DBT, official DuckDB matcher | 2 | 0/2 | 0/2 | Not comparable for the incomplete diagnostic subset |
| BIRD-SQL, raw generated SQL executed in SQLite | 6 | 2/6 (33.3%) | 2/6 (33.3%) | 37.04 / 28.47 |
| BIRD-SQL, actual delivered table versus SQLite reference rows | 6 | 2/6 (33.3%) | 3/6 (50.0%) | Same runs, not extra attempts |

The BIRD-SQL table comparison and raw-SQL comparison were both recorded by the
worker from the start. They are not interchangeable: for question 586 the
adaptive output table matches, but its DuckDB `ILIKE` cannot execute unchanged
in SQLite. The raw-SQL score remains zero; no post-hoc SQL rewriting is used.
Both measures preserve exact values and column positions. This is **BIRD-SQL
dev20240627**, not BIRD-Interact: P1, P2, interaction reward, and the historical
300-task a-interact results do not apply.

## Coverage and Accounting

- Lightweight: legacy has 60 valid outcomes, adaptive has 59. The unpaired
  legacy correct result is excluded from the common-pair table. On the common
  59, legacy uses 72 model requests and adaptive uses 75.
- Spider: the fixed diagnostic list is activity001, airport001, f1001, and
  movie_recomm001. Airport and F1 are valid pairs, both wrong under the official
  scorer. The earlier Activity pair was interrupted by an account-read guard.
  Movie has a valid incorrect legacy outcome, but the adaptive worker hit the
  1800-second infrastructure watchdog. These incomplete pairs are excluded,
  not silently scored as zero or retried.
- BIRD-SQL: fixed questions 0, 344, 586, 1470, 1023, and 94; two per difficulty
  across six databases, selected by database name and question ID before model
  outcomes. Two parallel workers; all 12 jobs completed and all 13 actual
  requests have matching usage receipts. No HTTP errors or unknown usage.
- BIRD legacy uses 117,823 input / 2,442 output / 103,614 cached input tokens;
  adaptive uses 82,941 input / 1,891 output / 73,694 cached input tokens.
  Cached input is a subset of input, not an additional input total.
- The final read-only account check at 23:10:57 HKT shows $1.832366 of observed
  debit across the shared window, including earlier interrupted attempts,
  and $123.88754 available. This is not a provider invoice or a BIRD-only
  charge. The read was spaced over 120 seconds from the previous quota check
  and made no model calls. Per-task attempts, responses, and token receipts
  remain available for reconciliation; absent usage is never assumed free.

## Interpretation

There is no demonstrated aggregate accuracy improvement in the lightweight
comparison. Of the three differing outcomes, two favor legacy and one favors
adaptive; first-generation stochastic differences also contribute. The Spider
subset provides no positive accuracy evidence and is incomplete.

BIRD has one more correct delivered table with adaptive, but six questions are
too few for a general improvement claim. Adaptive did not enter repair on any
of these six runs; legacy entered repair once and still returned a wrong
answer. Consequently this sample does not establish that the new repair loop
caused the additional correct table.

The controlled mechanism tests from the earlier upgrade remain separate:
they establish that specific observable failures can trigger review and repair,
not that all executable-but-wrong queries are detected. Keep the new policy
opt-in rather than replacing the production default on these results alone.

## Evidence

- `runs/upgrade_crossbench_20261029_r2/finished.json`
- `runs/upgrade_crossbench_20261029_r6/{manifest,finished,closed,readout}.json`
- `runs/upgrade_bird_sql_20261029_r1/{manifest,reference_self_match,preflight,finished,closed,readout}.json`
- Per-job `product_result.json`, `record.json`, `attempt-starts`, `usage-ledger`,
  request snapshots, and logs in those run directories.
- The BIRD run's `frozen-harness` archive matches every recorded harness hash;
  `final_account_snapshot.json` contains allowlisted quota fields only.
- Offline regression check: 59 tests passed for the BIRD trial guards,
  adaptive repair policy, and semantic observations.
