# Provided-database completion route

## Executed Result

A public-only rule was frozen across the same 62 tasks before archived scores
were read: every enabled, YAML-declared model lacking a SQL/Python implementation
must have an unambiguous existing relation covering all explicitly declared
columns. Invalid/ambiguous metadata blocks the route. This selects six tasks.

For these six, the experiment copied the **entire original starting database**
byte-for-byte as the deliverable. This does not evaluate SQL expressions,
transform rows, delete outputs, run DBT or regenerate an answer. Original and
submitted file hashes were checked before and after official scoring.

| Task | Official result | Mechanism |
| --- | --- | --- |
| f1003 | Correct | Provided-database reuse |
| mrr002 | Correct | Provided-database reuse |
| retail001 | Correct | Provided-database reuse |
| salesforce001 | Correct | Provided-database reuse |
| superstore001 | Correct | Provided-database reuse |
| divvy001 | Correct: original scorer completed in 230 seconds | Provided-database reuse |

The original six-task run obtained five correct and one scorer timeout. A
separate, unchanged official-scorer follow-up resolved Divvy as correct in 230
seconds, with input hashes unchanged. Thus all six selected provided databases
are now verified correct; the original timeout record is preserved, not
overwritten. **Model requests: 0; API cost: $0.**

This is an executed provided-input route, not a new six-task SQL-solving score,
not proof of 62-task accuracy and not a new SQL-reasoning gain. It is consistent
with the user's decision to permit original inputs while reporting their
no-model baseline separately.

Evidence:

- `runs/spider33_20261023/provided_completion_eligibility_r1/eligibility_manifest.json`
- `runs/spider33_20261024/provided_completion_execute_r1/manifest.json`
- `runs/spider33_20261024/provided_completion_execute_r1/report.json`
- `runs/spider33_20261024/provided_completion_execute_r1/official_raw_report.json`
- `runs/spider33_20261024/divvy_provided_original_r1/report.json`
- `runs/spider33_20261024/divvy_provided_original_r1/events.jsonl`

The coverage rule still does not prove semantic equivalence or freshness from a
matching table name. It is an experimental routing hypothesis, not a default
business correctness certificate. Original formal records remain unchanged.

## Clock-Proof Finding

The earlier suspicion that F1 only contained an unused insertion timestamp was
incorrect. Its stored drivers view derives `driver_current_age` from
`CURRENT_DATE`. A bounded SQLGlot projection-pushdown experiment did not prove
the dependent views clock-free; schema-qualified `main.date_part` remains an
unresolved anonymous function. No production guard was relaxed.

This does not show that podium counts actually depend on age. It shows that
the proposed static proof is insufficient. The whole-database reuse experiment
above is different: it preserves the original provided database and its view
definitions unchanged, rather than certifying those views as immutable SQL.

Evidence: `runs/spider33_20261024/unused_clock_proof_r1/evidence_v2.json`.
Seven bounded fixture methods passed; no public data rows, gold SQL or model
requests were used by that static proof experiment.

## Live Integration Gate

One separate `quickbooks003` pilot uses a frozen product source, the ordinary
project-agent process, explicit provided-relation mode, and the unchanged
20-HTTP-request task limit. It has one worker, no automatic retry/expansion,
durable request ledgers, and a quota-based stop-dispatch guard. That guard is
not a server-enforced dollar cap on an already active task.

The live pilot is terminal and **officially correct**: 10/20 actual requests,
400,728 input tokens, 3,008 output tokens, 15,725 cached input tokens,
134.766 seconds end-to-end, zero HTTP errors/unknown usage, and an observed
account delta of **$0.321296**. The Extraction call retrieved all 276 original
balance-sheet rows through its declared zero-model route; the ten requests
belong to the project agent. This is a post-hoc one-task integration diagnostic,
not a new full-cohort accuracy result or new SQL-reasoning success.

Evidence:
`runs/spider33_20261024/provided_live_pilot_r1/controller/quickbooks003__enhanced/trial/summary.json`
and `controller/pilot_accounting.json` in that pilot directory.

The whole-database route is now available as explicit, default-off
`--provided-completion-mode all_missing`. The common runner accepts an unchanged
database only with a trusted mode-specific receipt matching the actual initial
workspace digest and unchanged public contracts. Normal mode still rejects
unchanged-input submissions. Neither mode relabels original data as generated
SQL. Reused generator state is cleared between tasks.

Actual common-runner integration passed on F1 and Superstore (two official
successes, zero requests), and the full CLI preflight/trial path passed on
Superstore with `offline.invalid` credentials and a zero-request dispatch limit.
The no-model proof advertises `ready_for_trial=true`, `ready_for_model=false`;
an unexpected fallback cannot dispatch a paid generation.

Evidence: `provided_runner_integration_r1/report.json`,
`provided_completion_cli_preflight_r1/preflight.json`, and
`provided_completion_cli_trial_r1/summary.json` under `runs/spider33_20261024/`.

The fixed 62 tasks, product source and harness are frozen for a possible new
validation. All source inputs match the earlier completed cohort. No full paid
cohort has been launched; its separate budget authorization is pending.

Pre-launch review added mechanism-separated queue metrics: provided-input-only,
provided-relations-only (with an outer agent), mixed SQL/reuse, modeled SQL,
and unclassified/failed. Scorer unknowns remain visible separately. This prevents
pipeline totals from being presented as pure SQL reasoning. Per-task snapshot,
finalization and workspace metadata are cleared when reusing a generator.

The current prepared snapshot is `provided_validation_r2`; the earlier r1
preparation was superseded before any paid cohort job was launched. Source and
harness locks stop dispatch if changed. No permission for the pending full
cohort is inferred from the separate small-pilot authorization.

Final focused verification: **442 tests passed**. All 203 frozen source/harness
files match their runtime lock. Input fingerprints for all 62 tasks still match
the earlier cohort. No model request or paid cohort job is left running.

## No-Model Baseline And Attribution

The fixed-62 unchanged-input baseline is now fully resolved: **9/62 (14.5%)**,
53 incorrect, zero unknown, zero model requests. These nine include Divvy,
F1, both MRR tasks, Playbook, QuickBooks 003, Retail, Salesforce and Superstore.
This uses the official starting data as requested; it does not delete existing
result tables or relabel their reuse as SQL reasoning.

| Archived workflow | Total correct | Also correct without a model | Starting input failed, workflow passed | Starting input passed, workflow failed |
| --- | --- | --- | --- | --- |
| Control | 14/62 (22.6%) | 4 | 10 | 5 |
| Enhanced | 16/62 (25.8%) | 3 | 13 | 6 |

These are set intersections of separately measured existing outcomes, not a new
candidate union or a newly achieved improved score. The third column prevents
crediting provided answers as new reasoning. The fourth identifies actual
workflow improvements over the unchanged input, without claiming that every
individual SQL expression was newly inferred. The final column demonstrates
why blindly rebuilding already-provided results can regress quality.

Attribution receipt:
`runs/spider33_20261024/baseline_attribution_r1/report.json`.
Historical formal reports remain unchanged. A fresh improved full cohort has
not been run, and the 33% target is not established.

## Offline Readiness And Scoring

The prepared r2 queue completed all 62 offline checks with **61 ready and one
blocked**, and zero started HTTP requests. Divvy's gold-to-gold comparison
exceeded the queue's 180-second local scoring guard. Data loading took about
1.4 seconds; the original provided-input comparison ultimately completed in
230 seconds, of which about 216 seconds were sorting. This is a local scoring
performance issue, not a model failure or an account/quota error.

An experiment-only wrapper executes the pinned official comparison body while
memoizing repeated sorting and vector comparisons within one table comparison.
After review, unknown/stateful timezone types and non-boolean order flags fall
back to the original path. Cache memory and pair counts are bounded; no cache
survives between comparisons. Official files and matching rules are unchanged.
The original and cached Divvy provided-input comparisons both pass; the cached
follow-up completes in about 30 seconds. This wrapper is not enabled in the
production scorer and cannot be presented as model improvement.

Evidence: `divvy_matcher_profile_r1`, `divvy_provided_original_r1` and
`divvy_provided_memoized_r2` under `runs/spider33_20261024/`. The earlier cached
timing record incorrectly reported zero sort calls; r2 fixes this reporting
field and includes source/runtime/input integrity receipts. It does not replace
the earlier record. Supplementary focused regressions: **174 passed**, including
81 comparator differential and edge-case tests.

The offline queue's original 61/1 state is preserved. A separate uniform
360-second scorer-protection follow-up has now completed **62/62 offline gates**
with zero blocked tasks and zero model requests, under
`provided_validation_r2/offline_scoring360`. No cached comparator is enabled;
the actual 20-request model budget is unchanged. This creates new proofs rather
than silently rewriting a failed gate. No new paid cohort has been dispatched;
its separate budget authorization is still pending.

An actual official rescoring of the frozen public rule with archived enhanced
fallback candidates obtained **21/62 (33.9%)**, with unchanged input hashes and
zero scorer unknowns. This is a cached-output policy replay, **not a fresh model
accuracy result**. See `docs/extraction_provided_policy_replay_20261024.md` for
mechanism attribution, limitations, integrity verification and cost scope.
