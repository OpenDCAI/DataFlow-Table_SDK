# Provided-Input Routing: Fixed Policy Replay

## Results

| Evaluation | Correct | Accuracy | What Was Measured |
| --- | --- | --- | --- |
| Unchanged official starting database | 9/62 | 14.5% | Separate no-model baseline |
| Existing enhanced workflow | 16/62 | 25.8% | Previously completed model evaluation |
| Frozen provided-input rule with archived enhanced fallback | 21/62 | 33.9% | Newly rescored cached-output policy replay |

The replay really rescored the selected databases with the unmodified official
DuckDB matcher. It is not just adding historical success counts. All 62 tasks
are retained: 21 correct, 35 submitted but incorrect, six agent non-submissions,
and zero scorer unknowns. No prior formal result was replaced.

**This is not a fresh 33.9% model evaluation.** No SQL was newly generated in
this replay. The unchanged-input successes are not new SQL-reasoning gains.
The fresh model evaluation remains unverified; the active 33% goal is therefore
not marked complete.

## Method And Integrity

The routing rule was frozen from public project metadata before label joining:
reuse the original database only when every enabled, declared missing model has
one unambiguous provided relation covering all explicitly declared columns.
Otherwise retain the single candidate from the same fixed enhanced cohort.
There is no correct-answer lookup, best-of selection, judge or score-based retry.

The six provided-input selections all pass; the other 56 tasks contribute 15
correct archived model candidates. Relative to the previous 16 correct results,
the rule prevents five regressions on supplied results; it does not produce five
newly inferred SQL solutions. It also does not yet evaluate the additional
per-relation reuse/generation behavior of the newly prepared product version.

Independent verification found:

- All 62 routing decisions agree with the actual current production planner
  executed during offline preflight.
- All 56 archived fallback input fingerprints match the current task inputs.
- The six missing submissions are verified agent failures, not lost files,
  infrastructure failures or unknown attempts.
- All public inputs, candidates, official metadata and evaluator source remain
  hash-identical during rescoring. Candidate paths stay inside their original
  task/trial locations.
- An independent pre-existing 203-file runtime lock covers the production
  scorer wrapper as well as the provided-input planner. The executed replay
  script is preserved in the result directory.

Review identified two missing guards in the original replay helper (explicit
scorer-wrapper pinning and submission-directory containment). Verification of
the actual artifacts found neither source drift nor a path escape. The original
runtime/result is preserved; the helper is hardened for future use, with tests
also refusing infrastructure/unknown non-submissions as task errors. Focused
regressions: **203 passed, one skipped**. The skipped directory-symlink fixture
requires Windows privileges unavailable in this environment.

## Cost And Next Gate

Additional replay model requests: **0**. Additional API cost: **$0**. Historical
fallback generation was paid for earlier and is not included in that zero;
replay scoring time is not a new online-agent latency measurement.

The full 62-task offline gate is also complete: **62 ready, zero blocked,
zero model requests**, with four workers. Only the local scorer protection is
extended from 180 to 360 seconds so Divvy can be graded. The actual model budget
is still 20 shared requests per task, without grace or automatic paid retries.
The cached comparator experiment is not enabled in production.

A fresh fixed-62 model validation requires the separate pending budget
authorization. Its results must still distinguish provided-input-only,
provided-relation reuse, mixed reuse/SQL and modeled SQL rather than interpreting
the combined pipeline accuracy as pure reasoning improvement.

Evidence:

- `runs/spider33_20261024/provided_cached_policy_replay_r1/plan.json`
- `runs/spider33_20261024/provided_cached_policy_replay_r1/report.json`
- `runs/spider33_20261024/provided_cached_policy_replay_r1/verification.json`
- `runs/spider33_20261024/provided_cached_policy_replay_r1/frozen_runtime.py`
- `runs/spider33_20261024/provided_validation_r2/offline_scoring360/progress.json`

Cumulative request accounting is unchanged at 2,326 starts / 2,326 terminal
records. This replay and offline gate do not add to those paid attempt counts.
