# Extraction Evaluation Anomaly Resolution

Status: **in progress**. This is an evidence checkpoint, not a replacement for the frozen three-run report or a completion claim.

## Evidence and Scope

Machine-readable witnesses are in `packages/tableflow-bench/extraction/evaluation_artifacts/extraction_anomaly_resolution_20261108/`:

- `offline_audit_v2.json`: hash-linked archive review and replay of saved protocol failures; zero model calls.
- `checkpoint_v1.json`: four bounded protocol checks and the isolated Reddit scoring amendment.
- `ds_bird_solar_recorded_profile_health.json`: one independent whole-task health check, not merged into R3.
- `official_gold_inventory.json` and `chinook_official_recovery.json`: range-verified official ZIP inventory and selected-member recovery, with no original input replaced.
- `cli_and_archive_checkpoint_v2.json`: closed CLI mechanism checks, the bounded remote-tip search and the verified later DS financial window. V1 remains as an earlier cutoff.

All previous official exports stay unchanged. Recovery amendments must identify the original run, candidate/source hashes and any changed runtime. A delivered candidate is not automatically correct. Unknown or truncated evidence is not treated as a successful protocol check or as zero cost.

## Historical GPT Spider R1

The known GPT archive, final Claude archive and the two development archive references contain the R1 JSONL records but not its official score files, SQL edits or submitted DuckDB databases. R2/R3 have official score files. The archive README's statement that all three rounds were included is not supported by the actual R1 tree.

The archived R1 records contain 46 CC candidate flags and eight Codex candidate flags, but these do not establish official correctness. In particular, 51/67 archived Codex records have no workspace edits. They cannot be silently substituted for the later corrected-tool run discussed in the original conversation.

Recovery is therefore still open: search remaining explicit archive sources before admitting a separately named reconstruction/retest. Any new run must report its actual CLI and bridge versions and must not be presented as the recovered original R1.

The scoped search now covers 18 known origin tips, including refreshed `main` at `57e6758a11155a70e49f1aaa89605f4c8db9e9eb`. Only three tips contain GPT Spider results; each contains the same 26 paths, including R1 logs but no R1 candidate databases, changed SQL or official scores. No packaged archive was found under the searched results, evaluation-artifact or documentation trees. This closes that bounded tip search, not every possible historical commit or private storage source. A separately named baseline reconstruction is still needed.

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

The independent `alien_1` checks have now closed:

| Agent / diagnostic | Legacy 90s decision + 180s task | 20-request policy, no task deadline | Interpretation |
| --- | --- | --- | --- |
| Codex 0.147.0 / pilot04 | 7 requests, 61.54s, P1/P2 failed | 6 requests, 45.96s, P1/P2 failed | Both completed without transport/protocol errors; no improvement on this selected task. |
| Claude Code 2.1.226 / pilot01 | 20 requests, one unknown-usage receipt | Not admitted | Incomplete comparison; retained as an infrastructure/diagnostic failure. |
| Claude Code 2.1.226 / pilot02 | 20 requests, 118.50s, P1/P2 failed | 18 requests, 159.15s, P1/P2 failed | After the stream-normalization fix, all 38 requests have known usage and no HTTP/protocol errors. No accuracy gain on this task. |

Pilot01's final saved wire response was not empty: it had 1,035,194 bytes of SSE data, while the saved diagnostic prefix is truncated. The shared local normalizer discarded tool-call fragments and discarded usage when there was no visible text; the diagnostic wrapper also attempted unconditional JSON decoding of the original wire response. The generic correction preserves indexed tool calls, finish reasons and accounting independently of visible content, and leaves non-JSON validation to the production bridge. Offline tests verify these properties, including no invented closing SQL/tool arguments. The truncated historical capture does not establish whether its unseen tail contained usable tools or a usage frame, so this correction is not claimed to explain every historical DS failure. The separate Our malformed-visible-JSON replay remains valid and is not reclassified as this CLI defect.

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

At the later locally closed DS window (2026-11-08 09:48:54 UTC), the shared available balance is **327.821928 station units**. Its local inventory contains **16,168 DS requests, 16,168 receipts, zero conflicting journal identities and 32 unknown-usage receipts**. Unknown usage is included in account movement, not subtracted as free calls. The account counter was unchanged in two read-only checks five seconds apart, with no live local evaluation process found; this is not proof of external key exclusivity or absence of delayed provider charges.

The new hash-verified foreign-window evidence preserves GPT's original financial origin and its **350-unit stop / 20-unit physical reserve**. GPT's cumulative debit at that pre-admission checkpoint is **313.576914**, leaving **36.423086** under the existing stop line. The shared physical balance is not the same thing as permission to spend beyond that original model-cycle allowance. Later reconstruction admissions are recorded separately below.

## Independent GPT Spider Baseline Reconstruction

`gpt_spider_cli_reconstruction_checkpoint01.json` starts a separately named CC/Codex reconstruction over the same fixed 67 public tasks. It is not recovered original R1. The first CC task produced a real edited project and a correct official submission. The initial Codex configuration produced a tool-less final answer; its harness attempt and cost are retained but superseded as a configuration incident, not treated as evidence of agent incapability.

An isolated same-configuration Codex probe confirmed that its translated request had no tools. Supplying the bridge's existing model metadata as an explicit local `model_catalog_json` changed the native CLI projection to `shell_command` plus `apply_patch`; a real four-request diagnostic then created the requested SQL file. The local catalog option is documented in the [official configuration reference](https://developers.openai.com/codex/config-reference). The adapter is model-neutral and opts into this mode explicitly; old frozen configurations are not silently rewritten.

At the four-call diagnostic ceiling, retries exposed a local quota-polling ordering defect. No fifth model request was admitted, but repeated balance queries caused HTTP429 on the balance endpoint. Its financial closure was therefore performed afterward, without any repeated inference. The reconstruction adapter now terminates over-budget requests locally before quota polling. The settled diagnostic has four starts, four known-usage receipts, no unclosed requests, and a verified file operation; its interrupted original closing step remains disclosed.

The corrected Codex benchmark task then used 19 actual upstream calls, edited and materialized the project, and passed the official matcher. CC's prior valid result was retained without rerunning it. The new controller entered four-way parallelism only after this real delivery gate. The original Codex automatic-review workspace-write policy is retained: a zero-API mock test showed that changing it to static no-approval caused local execution-policy rejection. Automatic-review model requests also count toward the 20 actual-call cap; no security policy was bypassed to make the probe pass.

This reconstruction retains the legacy CLI edit-and-materialize contract rather than automatically submitting unchanged starting databases. Latest Our separately permits declared provided-input reuse. The results must therefore retain this comparability limitation and the no-model baseline attribution; they are not a fully matched causal estimate of the product upgrade. All attempts, including superseded harness attempts and probes, remain in GPT's original cumulative financial scope. The first published checkpoint is partial, not a finished three-round baseline table.

The balance endpoint subsequently returned another HTTP429. The original 30-second broker treated a temporary quota-read failure as a permanent stop; `analytics_engineering001` and `xero_new001` in the CC branch were interrupted by that local admission guard. Their raw summaries initially classified them as agent failures, but explicit guard tracebacks identify them as control-plane failures. An independent continuation preserves all 13 genuinely valid CC/Codex outcomes, including wrong answers, and permits just one recovery admission for those two guard-interrupted jobs. All original files and charges remain intact.

The amended broker polls every 120 seconds, pauses new task dispatch on transient read failures, and lets an active task use only a still-verified cache no older than 300 seconds. Once stale, it waits locally for at most 600 seconds without admitting a model request. Known cumulative-budget, reserve and authorization stops still take effect immediately. Admission failures are explicitly classified as infrastructure outcomes, and an unavailable final balance no longer prevents durable result closure. These are operational changes, not changes to task prompts, SQL policy, the fixed cohort or the 20-call cap. The cumulative limit remains 350 station units from the original origin, not 350 more units for this continuation.

## Generic Spider Compatibility and Resource Readiness

`gpt_projection_compatibility_replay_v3.json` stages a fresh copy of the frozen GPT product and changes only `core/output_contract.py` to its reviewed `3102a594` implementation. The change supports SQLGlot's older `union_scopes` interface as well as `set_operation_scopes`; it does not add task names, schema answers or a new prompt. Public-SQL replay covers 55 model definitions from Provider and the two QuickBooks projects: the old implementation raises three compatibility exceptions and the amended implementation raises none. The same real retrieval layer also stops crashing on these public definitions. This is not a restoration of the exact failed prompt or evidence of higher benchmark accuracy.

The bounded original-log inventory identifies ten affected, unscored trials: nine GPT task/round records and Claude R3 Provider. Each has zero recorded request-journal events before the exception. Their old results remain unchanged; future recovery must explicitly disclose the compatibility amendment.

Memory checks use an opt-in shared DuckDB execution policy, not source filtering: full relations are exported and symmetric `EXCEPT ALL` still checks every row, including duplicates and NULLs. Absent the explicit environment settings, the old execution defaults remain unchanged. The policy is recorded in each trial configuration and its helper is included in the harness fingerprints. No model-name branch is added.

| Offline check | Engine / process-tree memory | Observed result |
| --- | --- | --- |
| NBA largest-relation probe | 512MiB / 2GiB | All 12,300,000 rows and 18 columns round-trip with zero mismatches; peak process-tree allocation 703,188,992 bytes. |
| NBA complete offline preflight | 512MiB / 2GiB | Gold self-match, full bridge, real Entry execution probe and dbt parse pass; peak 1,634,340,864 bytes. |
| Provider first preflight | 512MiB / 2GiB | Full-export engine allocation fails; the closed unsuccessful attempt is retained, not omitted. |
| Provider complete offline preflight | 1024MiB / 3GiB | Passes; peak 2,001,457,152 bytes. |
| QuickBooks 001 / 002 complete offline preflight | 1024MiB / 3GiB | Both pass; peaks 1,653,768,192 / 1,653,198,848 bytes. |

These checks made **zero inference calls**. The process limits above are diagnostic protections, not a silent replacement of the approved 8GiB formal trial-tree policy. The first public offline-preflight witness is `spider_offline_recovery_preflights_v1.json`, backed by 89 passing regression tests. Offline readiness does not count as a scored task; no new correct answer is claimed.

The subsequent `spider_offline_recovery_preflights_v2.json` verifies all six affected public projects (NBA, Provider, QuickBooks 001/002, ATP Tour and Airbnb) under the same 1024MiB bridge / 3GiB diagnostic process-tree policy. All six full offline preflights pass. ATP Tour peaks at 2,068,131,840 bytes and Airbnb at 1,650,835,456 bytes. The witness also retains the failed Provider 512MiB attempt, explicitly without a benchmark score or a fabricated missing console trace. Its test evidence contains **97 passed, zero failures/errors/skips**; the original JUnit file is published alongside the witness. These are still no-inference readiness checks, not six successful model solutions.

`gpt_spider_cli_reconstruction_checkpoint04.json` records 92 closed CC/Codex reconstruction attempts at its immutable cutoff. CC has 43 valid outcomes, 32 submissions and eight correct; Codex has 41 valid outcomes, 26 submissions and five correct. Each has four reference-blocked cases. Forty-two cohort entries remain unclosed at that cutoff. The GPT-cycle debit is 334.822630 station units, including earlier benchmarks, diagnostics and failures; the original 350-unit limit has not been reset. These are partial rates, not final baseline scores.

## Closed GPT Reconstruction and Newly Reproduced DS Transport Defect

The independent GPT Spider reconstruction has closed all **134/134** planned agent/task entries. CC has63 valid outcomes,48 submissions and14 correct (14/67=20.9%); Codex has63 valid outcomes,41 submissions and7 correct (7/67=10.4%). Both retain the same four official-reference gaps. Original R1 is still not recovered. The closing-quota exporter uses the actual controller closing sample, rather than a possibly older broker cache; `gpt_spider_cli_reconstruction_closed_v2.json` records the original GPT-cycle debit **344.288986 station units**. The earlier local closing export remains an earlier cache-based cutoff, not a second run.

The original DS financial origin is preserved by `ds_accounting_window03`: the newly closed GPT interval contains1,939 requests and1,939 receipts, zero unknown usage and no conflicting identities. Excluding only that hash-verified foreign-model interval leaves DS's original cumulative debit205.500224 station units at the pre-diagnostic cutoff, not a new350-unit allowance.

An independently named `polar_11` options pair stopped before its treatment arm:18 total agent/simulator requests have receipts, but one recorded receipt reports unknown usage. Its complete saved130,521-byte SSE response actually contains500 reasoning tokens, no visible content, a `length` finish and complete final usage. The older frozen BIRD normalizer discards the envelope when visible content is empty. Exact offline replay through the reviewed shared normalizer retains the500-token usage and finish reason without promoting reasoning into an answer. A synthetic second response then proves the unchanged500->4000 bounded format-retry path is reachable; the synthetic response is not a real task answer. The original receipt stays unchanged. This is a local defect for empty-visible replies, **not** a retraction of the earlier malformed-visible-JSON replay.

The subsequent normalizer-only single-task check retained the exact3102 product and original format-retry options. All seven requests have known usage. It then failed at the official user simulator: another complete response used its500-token window entirely for reasoning, with no visible user answer, and the old `.strip()` call propagated a local HTTP500. This is not an authentication or insufficient-balance response. Neither selected diagnostic is merged into formal R3, and the stopped two-arm check is not presented as a completed comparison.

The shared native simulator adapter now has a **default-off**, explicitly configured, at-most-one retry for an empty, length-finished response with known input/output usage. A successful original response is unchanged. A retry changes only its output window, not the official prompt; it cannot expose reasoning or fabricate an answer. This changes simulator recovery policy and must be disclosed in any future independent run. It does not change Our product code or increase its20-call solver allowance. A third selected check is permitted only as a separately frozen diagnostic after the offline tests, not as an automatic task retry or a replacement R3 result.

`docs/extraction_resolution_six_groups_checkpoint02_20261108.md` provides the six-group amended checkpoint. It incorporates Claude R2's same-candidate offline wrong score and DS R3's finite infrastructure closure, retaining all original scores. The reconstruction is an additional separately labeled measurement, not a synthetic historical R1. Remaining protocol and resource recovery work is explicitly unfinished.

The goal remains open until justified protocol/deadline corrections are independently validated, feasible unscored items are resolved or evidenced as external gaps, and the final amended six-group comparison and all-attempt costs are published. No selected successful retry will be inserted into a frozen formal run.
