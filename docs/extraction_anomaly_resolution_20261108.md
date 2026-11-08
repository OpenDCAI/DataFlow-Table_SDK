# Extraction Evaluation Anomaly Resolution

Status: **in progress**. This is an evidence checkpoint, not a replacement for the frozen three-run report or a completion claim.

## Evidence and Scope

Machine-readable witnesses are in `packages/tableflow-bench/extraction/evaluation_artifacts/extraction_anomaly_resolution_20261108/`:

- `offline_audit_v2.json`: hash-linked archive review and replay of saved protocol failures; zero model calls.
- `checkpoint_v1.json`: four bounded protocol checks and the isolated Reddit scoring amendment.
- `ds_bird_solar_recorded_profile_health.json`: one independent whole-task health check, not merged into R3.
- `official_gold_inventory.json` and `chinook_official_recovery.json`: range-verified official ZIP inventory and selected-member recovery, with no original input replaced.

All previous official exports stay unchanged. Recovery amendments must identify the original run, candidate/source hashes and any changed runtime. A delivered candidate is not automatically correct. Unknown or truncated evidence is not treated as a successful protocol check or as zero cost.

## Historical GPT Spider R1

The known GPT archive, final Claude archive and the two development archive references contain the R1 JSONL records but not its official score files, SQL edits or submitted DuckDB databases. R2/R3 have official score files. The archive README's statement that all three rounds were included is not supported by the actual R1 tree.

The archived R1 records contain 46 CC candidate flags and eight Codex candidate flags, but these do not establish official correctness. In particular, 51/67 archived Codex records have no workspace edits. They cannot be silently substituted for the later corrected-tool run discussed in the original conversation.

Recovery is therefore still open: search remaining explicit archive sources before admitting a separately named reconstruction/retest. Any new run must report its actual CLI and bridge versions and must not be presented as the recovered original R1.

## DeepSeek BIRD Protocol

The replay concerns the last reply of each structured-output failed task, not every request made by that task.

| Frozen run | Failed tasks | Full captures replayable | Content preserved by recorded normalizer | Optional closure-only feasibility |
| --- | ---: | ---: | ---: | ---: |
| R1 | 21 | 14 | 14/14 | 5 |
| R2 | 21 | 17 | 17/17 | 5 |
| R3 | 66 | 62 | 62/62 | 10 |

The other 7/4/4 captures are truncated or cannot be completely decoded. No full-response claim is made for them. For all replayable cases, the same malformed text survives the exact recorded buffering/normalization code; the evidence does not support local loss of closing JSON during normalization. This does not identify which upstream component caused the incomplete response.

Many failures end inside a string or a required field. Adding braces cannot fix them without inventing content. Closure-only feasibility is not a quality gain, and experimental EOF closure remains disabled.

Four small checks compared provider JSON mode with the same prompt without the provider `response_format`: one synthetic knowledge lookup and one exact hash-reconstructed historical initial request in each mode. All four produced complete, parseable responses. These observations do **not** justify changing the default protocol mode or claiming population-level recovery.

An independent `solar_M_4` whole-task check then used the exact recorded `3102a594ca8ce755b448aa5add74ed4dbe6c2956` profile: 17 solver requests, two official submissions, P1/P2 both passed, 216.03 seconds. The original R3 failure is retained. The saved raw captures for its last three responses exceed the capture bound, so their detailed wire shapes are explicitly unknown; task acceptance and accounting are separately witnessed.

## Historical DeepSeek CLI Scores

| Agent | R1 local timeouts | R2 local timeouts | R3 local timeouts |
| --- | ---: | ---: | ---: |
| Claude Code | 147/300 | 276/300 | 294/300 |
| Codex | 117/300 | 249/300 | 274/300 |

Recorded per-decision timeouts changed from 150 seconds in R1 to 90 seconds in R2/R3. The adapter applies `min(decision_timeout, remaining_task_time)`; recorded R3 exceptions include only six or 34 seconds remaining. Thus the low scores cannot be interpreted solely as agent capability. This is not yet proof that a more permissive budget would solve the tasks. A separately identified, corrected deadline/tool-chain comparison remains necessary; old timeout outcomes are not erased.

## Spider Scoring Coverage

The fresh official `dbt_gold.zip` inventory lacks `airbnb002`, `biketheft001` and `google_ads001`. The same missing-gold mismatch was reported in [upstream issue 101](https://github.com/xlang-ai/Spider2/issues/101); the issue is closed but does not publish replacement gold files. This is an external scoring-input gap, not a model retry opportunity. The separate `gitcoin001` starting-input absence remains outside the historical fixed 67-task cohort.

Freshly recovered `chinook001/chinook.duckdb` has SHA256 `9a1d785fc1d6bc221f9e5381cdb3358b86df994f4dfe89545e2d0df0b5590aa9`, identical to the frozen local gold. It lacks the required `dim_customer` table, so redownloading that same official member does not resolve the scorer contract mismatch. No gold table is synthesized.

Claude Spider R2 `reddit001` had a retained candidate but the original scorer hit `MemoryError`. An isolated, no-model official re-score completed with score zero and no scorer error. The explicit amendment is: valid outcomes 59 -> 60, submitted/scored 55 -> 56, correct **23 unchanged**, remaining unscored 8 -> 7. Fixed-cohort accuracy stays 23/67 = 34.3%.

GPT `provider001`, `quickbooks001` and `quickbooks002` include a confirmed SQLGlot API compatibility crash (`Scope.set_operation_scopes` missing). The generic compatibility implementation already used by the repaired DS profile is available; a GPT recovery must disclose this change rather than call it the unchanged original product.

A finite DS Spider R3 transport-only recovery has closed for seven tasks, with four workers, the same frozen product, 20 solver calls/task and the existing 8GiB trial-tree protection. Its 55 earlier valid correct/wrong outcomes were retained. Six recovery outcomes are valid: four unsubmitted failures and two submitted wrong answers. SAP still returned an upstream error. The amended R3 therefore has **61 valid outcomes, 39 submitted/scored, 17 correct**, with six unscored cases: four reference-input cases, NBA's resource limit and SAP's transport failure. Fixed-cohort accuracy stays 17/67 = 25.4%; there is no correctness increase. All 127 recovery starts have receipts; one receipt has unknown usage, which is not treated as free. The independent amended export is `ds_spider_r3_recovery_closed_v1.json`.

The original exporter assumed every continuation lived beside `campaign.json`. The recovery output lives in a different run directory, so that assumption incorrectly selected the Claude product fingerprint. The corrected resolver follows the declared original campaign only inside the same workspace, requires identical model, financial origin and explicit product authorization, and still checks every frozen source fingerprint. No old manifest or product source was changed to pass the check.

## Cost and Remaining Work

The four format checks observed 0.003088 station balance units; the separate whole-task health window observed 0.056612. These are numeric account-counter movements, not verified cash USD or token-price invoices. All 21 diagnostic requests have paired receipts and known usage. A failed health-check launcher was retained as a zero-model-call startup incident, not hidden. The cumulative DS model-cycle debit was about 201.85 units when the seven-task transport recovery was prepared; that recovery's spending must be added, not reset.

At the recovery export cutoff, the cumulative DS cycle debit is **205.067656 station units**, with 328.254496 units physically available on the shared account. This includes diagnostics and failures, not just valid outcomes. The original per-model 350-unit admission stop and 20-unit physical reserve remain in force. Before switching paid work to GPT, its accounting must include a hash-verified, closed DS window; the original GPT financial origin must not be replaced with the current balance.

The new CLI deadline diagnostic uses a response-format finalization reminder rather than Spider's workspace-edit reminder. It is an explicit, model-neutral harness option; existing workspace behavior is unchanged. Both new arms use the same option and bridge, so the intended comparison changes only the wall-clock policy: 90s/decision plus 180s/task versus 600s transport with no task deadline, both under 20 actual solver requests and an 1800s infrastructure guard. The pilot is independently named and does not reconstruct the original gateway state or overwrite historical CLI scores.

The goal remains open until GPT R1 is recovered or independently measured, justified protocol/deadline corrections are independently validated, feasible unscored items are resolved or evidenced as external gaps, and the amended six-group comparison and all-attempt costs are published. No selected successful retry will be inserted into a frozen formal run.
