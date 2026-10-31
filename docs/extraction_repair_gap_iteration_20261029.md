# Repair-gap iteration, 2026-10-29

## What the audit actually found

The preceding adaptive-policy run has 59 valid lightweight outcomes. Eleven
are wrong under its saved scorer; seven of those never escalated to repair.
Zero-model replay of the saved SQL against the original public inputs finds
one newly reviewable miss: a singular employee/extremum request returns six
employee rows. No previously correct outcome acquires a new review trigger in
this replay. This measures detection coverage only, not recovered accuracy.

Three of the seven unrepaired misses are variants of the mountain-photo task.
Its public question asks for photo IDs/names, while its reference query selects
mountain IDs/names and adds `height > 4000`, which the question never specifies.
The fourth variant has the same input issue but had already entered repair.
These are not evidence that an agent should infer an undisclosed threshold.
The remaining three unrepaired misses involve uncertain source/key selection
or aggregation/entity grain. We do not have a safe deterministic correctness
oracle for them and do not pretend to cover them by adding generic retries.

BIRD-SQL question 1023 separately has conflicting public evidence and reference
SQL: the evidence explicitly specifies `overall_rating < 65`, but the reference
uses inclusive `BETWEEN 60 AND 65`. Both previous outputs follow the public
evidence. The original scores are preserved, not retrospectively increased.
Neither the reference threshold nor reference SQL is passed to generation.

## Generic changes

1. Soft result-shape review: a narrow singular-extremum request with multiple
   returned rows, or explicit uniqueness with observed duplicate output rows.
   Plural/tie requests and negative uniqueness instructions are excluded.
2. Bounded TRY_CAST observations: evaluate direct-column casts on at most 128
   cached source rows and report non-NULL values that become NULL. This also
   detects executable scalar aggregates that silently lose malformed inputs.
3. Close the postprocessing bypass: in the opt-in adaptive policy, validate
   the fast result after existing local/precision postprocessors, before
   deciding whether to repair. Recheck the repaired result after its own
   postprocessors. There is still one bounded repair episode, not recursion.

These observations do not automatically add LIMIT, DISTINCT, drop rows, fill
zeros, change SQL or declare semantic failure. The existing agent can inspect
evidence, propose different SQL, or retain an intentionally lossy/multirow
answer with a SQL-and-evidence-bound review receipt. Public hard contracts
cannot be waived. The production default remains legacy.

## Validation and Fresh Evaluation

- Final focused regression: 207 tests passed; the 22 warnings concern JUnit
  record-property formatting, not failing assertions. This includes a check
  that repair postprocessing cannot bypass a hard contract or recurse, and
  simulated Windows metadata-read-lock tests.
- Public-only replay evidence:
  `runs/repair_gap_iteration_20261029_r1/public_only_replay.json`.
- Fresh comparison root: `runs/repair_gap_validation_20261029_r1`.
  Control is the frozen pre-change adaptive policy; candidate is the upgraded
  adaptive policy. Both use the same model, inputs, profile and actual 20-call
  limit, rather than comparing new adaptive against legacy a second time.
- Fixed cohorts: 60 lightweight tasks, the same six BIRD-SQL tasks, and two
  Spider2-DBT diagnostics (airport001, f1001), each in both versions. No old
  answers are reused. All original scoring, including the noted question/
  reference discrepancies, remains unchanged and is reported separately.
- Up to four workers total, at most two per benchmark. Every task has a zero-
  model preflight; all real attempts and failures are journaled. No paid retry.
- The existing shared observed-account $5 stop threshold remains in force;
  approximately $1.83 had been observed before this iteration. There is no
  reset of that ceiling. Quota reads are spaced by at least 120 seconds;
  transient account-read failure pauses dispatch rather than cancelling
  healthy in-flight work.
- `progress.json` tracks dispatch and observed cost; `finished.json` preserves
  every completed outcome; `readout.json` automatically summarizes only common
  valid pairs. A detected gate is not counted as a repaired answer.

No improvement in fresh benchmark accuracy is claimed until those outcomes
have been scored. The deterministic replay cannot substitute for this test.

## Operational Interruption

One main-controller status-file replacement hit a Windows reader lock. The
first controller snapshot and its closed state are preserved. The I/O helper
now retries transient locks; a persistently unavailable progress frame may be
skipped, but result/ledger writes remain mandatory. Recovery retained valid
outcomes and did not retry paid starts. Two interrupted apartment-l3 outcomes
remain infrastructure exclusions. A BIRD phase that had no write-ahead model
start uses a fresh paid_resume01 destination, preserving its original marker.

## Interpretation Controls

The reporter audits equality of initial request-payload hashes. For example,
the customer-complaint pair received identical first-generation requests, but
the upgraded fresh run solved it immediately without repair. That success
must not be credited to the new review gate. After the main queue finishes,
an optional single-case controlled probe uses the exact prior wrong SQL and
public inputs in both frozen versions, with at most four actual requests per
version and a check of the remaining observed budget. Its outcome is separate
from the fresh benchmark scores, whether it succeeds or fails.

An offline warm-sample cast-observer timing run (60 cached rows, 30 repeats)
measured median 14.70 ms before and 16.46 ms after. This is not end-to-end
latency and does not include data loading or model calls.
