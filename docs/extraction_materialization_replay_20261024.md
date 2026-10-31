# Latest-source replay: no measured gain

## Result

The same public, outcome-independent late-write rule selected five cases from
the fixed62 run. All five were replayed, including the previously correct case.
No new SQL was generated, edited by hand, chosen by gold, or merged into the
original formal records. The official matcher scored the rebuilt candidates.

| Case | Previous candidate | Latest saved SQL rebuilt |
| --- | ---: | ---: |
| activity001 | 0 | 0 |
| analytics_engineering001 | 0 | 0 |
| netflix001 | 0 | 0 |
| social_media001 | 0 | 0 |
| workday002 | 1 | 1 |
| Total | 1/5 | 1/5 |

This is a reconstructed-workspace, posthoc execution diagnostic, not fresh
generation or a new fixed62 score. It establishes no accuracy improvement.
The actual fresh result stays 17 confirmed correct out of 62, with three unknown
transport outcomes; 33% remains unachieved. Repeating the whole paid run merely
for this fix is not justified by these observations.

Canonical result: `runs/spider33_20261024/materialization_replay_r2/report.json`.
All five original candidate databases, saved SQL, public metadata, and summaries
were hash-checked unchanged. All five frozen replay-runtime files match their
saved SHA256 manifest. No model or gateway balance call was made; additional
evaluation API cost is zero. Historical cumulative request accounting remains
3210 starts and 3210 terminal requests, unchanged by this work.

## Replay corrections

An initial local replay exposed two execution-policy problems before all five
could be scored. That partial diagnostic remains under `materialization_replay_r1`.
The corrected uniform replay, not a best-of selection, supplies the table above.

- Input bindings created during preparation must not be classified as new agent
  edits. A prepared-source baseline now separates them; only hash-verified
  retirement of a harness-owned passthrough adjusts that baseline. This avoids
  pulling unrelated, unchanged models into a focused refresh.
- A failed DBT test is not proof that model SQL failed to materialize. The runner
  now distinguishes validation failure from fresh output creation using a new
  `run_results.json`, matching invocation IDs, the manifest dependency graph,
  and successful statuses for all required model/seed outputs. Skipped or failed
  descendants, stale artifacts, and source changes during the run cannot pass.
  This permits official scoring of a genuinely fresh candidate even if a public
  uniqueness test fails. It does not call that candidate correct.

Real DBT integration and unit tests cover these conditions, including a terminal
uniqueness-test failure after all required outputs have been built. Across the
runner, adapter, revision, audit, replay, and reporting suites, 134 tests passed.

## What Changes The Next Experiment

The local repair cannot fix an incorrect query. Saved evidence includes Activity
reading its own generated result, Netflix replacing a classification with
unfiltered UNION ALL branches, Analytics failing a declared uniqueness check,
and Social Media changing upstream reporting/grain choices. These are concrete
semantic risks; no reference SQL was used to patch them.

The fresh-run action audit covers all62 tasks and excludes zero-call baselines
from budget-exhaustion counts. Of 39 submitted wrong candidates, 23 used fewer
than20 HTTP requests and16 used the full allowance. In the59 valid outcomes,
there were679 outer decisions and868 total model requests, including207 file
reads. These counts do not prove that every outer call is unnecessary or that
batching would preserve quality.

Evidence: `runs/spider33_20261024/fresh_action_budget_audit_r1.json`.
Simply increasing the step limit or replaying existing SQL is therefore not the
priority. The next opt-in architecture to inspect is public-contract-first
generation: derive unambiguous output identities/columns from authorized
metadata, remove the outer model's speculative SQL proposal, and call the real
ExtractionEntry directly. Ambiguous configuration or dependencies must retain
an explicit fallback under the same shared20-request budget. A metadata plan
alone, lower call count, or passing tests will not establish a quality gain.
