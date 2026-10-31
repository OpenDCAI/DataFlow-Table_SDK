# BIRD-Interact Full-300 Paired Evaluation

## Scope

- Fixed historical a-interact 300-task manifest; old Our (`control52`) versus frozen current Our.
- Same `claude-sonnet-5` model and gateway, official PostgreSQL inputs, official scoring and v2 user simulator.
- No Claude Code or Codex reruns; no BIRD-SQL substitution or historical-answer merging.
- Each worker processes a task pair sequentially, alternating which version runs first. Distinct workers never share a task database.
- Four isolated service workers after the first valid pair; 20 actual agent model requests and 40 official actions per task. Official bird-coin budget remains enforced.
- Common action output ceiling: 4000 tokens; repair plan 500; query specification 700. Model calls for these stages all count toward 20.
- 1800-second infrastructure watchdog, not a 300-second solution deadline. No automatic retries of valid incorrect results; at most one retry of infrastructure failures.
- The unchanged shared action runner retains its historical limit of two submissions per phase and patience=3 bird-coin accounting. The two-submission limit is a shared harness setting, not a claimed requirement of the benchmark paper. Both versions have identical limits, in addition to the common 20-call cap.

## Restored Environment

Docker Desktop remained unusable. An independent Docker Engine runs inside Ubuntu-24.04 WSL, with a narrowly scoped daemon proxy on localhost:7897. No Desktop factory reset or original volume deletion was performed.

PostgreSQL is bound to localhost:55432. The official image's embedded databases did not contain the expected split-table schema. The public SQL archive was restored into separate databases, validated, and promoted; original image databases were retained as backups. All 18 expected databases and all 175 expected business tables are present (181734 rows in total). Foreign-key creation was postponed until all corresponding source tables existed; enum definitions were loaded once from the provided SQL. No source rows or task answers were altered.

The 54 public schema/knowledge files are pinned to Hugging Face revision `7435794ee1688d1915a83bbda6eaa2f8c729f563` and individually validated against their Git blob hashes. Restored scoring data matches the historical original GT file hash; provenance is recorded separately.

## Verification

- 163 offline accounting, dispatch, manifest, scoring-restoration and existing BIRD tests passed, including regression coverage for stale inherited gateway configuration.
- Both frozen source versions completed a mocked-agent smoke test with zero upstream calls; these outputs are not evaluation results.
- Actual official query and management oracle tests both passed P1 and P2 without model calls; these outputs are not agent results.

## Output and Accounting

Active output: `runs/bird_interact_20261027/full300_paired_20261027_v4`.

The suffix `v4` identifies runtime restoration corrections, not the fourth experiment repetition. Earlier `runtime_r1` and `runtime_r2` directories contain no paid evaluation jobs. The v3 initial task exposed a stale simulator endpoint: seven agent calls succeeded against the new gateway, but a simulator call used the old ZCloud environment and failed with HTTP 403. That trial is infrastructure-invalid and preserved. Its observed new-account deduction was USD 0.064894. No valid result was discarded. Both source snapshots remain the original frozen pair.

The WSL simulator now receives the freshly loaded gateway credential over launcher stdin (never command-line arguments). The official simulator's internal schema request is routed to its own worker's mounted DB service. Simulator initialization fails rather than silently continuing without schema. Two real simulator calls succeeded against the new gateway before the corrected queue was started; all preflight calls, including one additional rejected old-endpoint probe, are retained under `trials/transport_preflight`. These are not agent score records.

Each upstream request has a durable start and receipt record, including simulator requests, HTTP errors and missing-usage cases. Missing usage is marked unknown rather than zero. Aggregate records are append-only, with first valid task results retained rather than selecting the best retry outcome.

Opening observed account balance: USD 147.627644. Read-only balance checks run every 120 seconds. Dispatch stops after USD 100 observed account deduction, at USD 20 remaining, or on authentication/unknown-usage faults. In-flight work may cause overshoot; the account delta is not solely attributable if another client shares the credential. These are local guardrails, not server-enforced billing limits.

Live summaries: `progress.json`; detailed records: `records.jsonl`; request accounting: `trials/<arm>/<task>/attempt-NN/{agent,simulator}/`. The PowerShell monitor is `experiments/bird_interact/watch_comparison.ps1`.

## First Real Pair and Parallel Admission

At 18:12 Hong Kong time, both versions had completed `alien_1`, and the queue had automatically admitted four subsequent task slots. These are genuine agent results, not oracle results: both versions submitted SQL twice and failed P1; neither had an infrastructure failure or reached the 20-call ceiling. Control used five model requests and 505.3 seconds; current used twelve and 389.6 seconds. This single task does not establish a quality or speed advantage. One control model HTTP request alone took 343.3 seconds.

Thirty-eight completed formal model/simulator requests had known usage and HTTP 200; active requests were still in flight. The retained rejected setup probe remains visible in aggregate accounting, but is not a formal task failure. Observed balance was USD 147.250080, versus session opening USD 147.627644 (about USD 0.378 deducted including setup and the earlier invalid trial). The active v4 run's own observed deduction was USD 0.297618. These figures are account observations, not a calculated invoice.

## Audited Common Client-Wait Revision

At 18:28:59, the three-consecutive-infrastructure-failure guard stopped the coordinator. OS inspection confirmed the coordinator was gone and every task slot was terminal. Four tasks had local HTTP read timeouts; two further tasks were interrupted by the protective stop. Eight valid outcomes were retained. The current version had one official P1/P2 success; this is too small a sample for a gain claim.

The shared client originally waited only 120 seconds for a two-stage simulator whose individual model calls could each take 180 seconds. The client could time out and release a worker while its simulator was still running. Some delayed calls later succeeded, while others hit the simulator's own model timeout. An upstream parser failure was also swallowed by the official convenience wrapper, allowing a pointless generator call afterward.

The common infrastructure revision does not modify either Extraction source, model, successful simulator prompts, official scorer, output cap, bird-coin accounting, two-submit policy or 20-agent-call cap. The composite ask-user client now waits up to 1260 seconds; each simulator model request has the same 600-second network-read timeout as an agent request. These requests are sequential, not an extra concurrency allowance. Submission HTTP waits are 420 seconds. The existing 1800-second whole-task infrastructure watchdog still applies. Network read timeouts are not hard upstream billing limits.

Simulator transport errors now propagate as infrastructure failures rather than producing fictional clarification answers or dispatching the second simulator call. A failed simulator ledger also blocks the next agent model dispatch. Valid wrong results are not retried. The first `service_wait_r1` edit was prepared while the coordinator was already stopped; `service_wait_r2` is the deployed revision. Original runtime files/hashes, applied hashes, boundary receipts and the resolved stop marker are retained under `runtime_revisions/`; task records identify the new revision explicitly. These are infrastructure-only revisions, not a hidden change of evaluated algorithms.

Before restart, all 132 started requests had terminal receipts; there were no orphan or duplicate request IDs. Three receipts had unknown usage, including the historical rejected setup probe, and are not called free. All four restarted service identities were verified against the same new gateway. The coordinator resumed at 18:38 with existing valid outcomes skipped and only eligible infrastructure cases retried once. At 18:44, the new coordinator and four task processes were confirmed live, with four requests in flight and no new completed task outcome yet. This establishes resumed execution, not that the latency problem is solved. The observed account balance was USD146.331482.

## Identical-Request Serial Diagnostic and Two-Worker Continuation

The four-worker continuation also encountered genuine 600-second `requests.ReadTimeout` failures in both an agent call and simulator calls. It again stopped through the bounded circuit guard. The earlier client-wait correction therefore did not solve the whole latency problem.

The stalled second request of current/alien_3 was reconstructed offline using the actual frozen agent and its recorded first schema action. Both the first and second canonical JSON payload SHA256 hashes matched the original dispatch journal exactly. No model was called for reconstruction. The recovered second payload was then sent once, serially, only after OS liveness and closed request ledgers confirmed the evaluation was stopped. It returned HTTP200 in 5.375 seconds with known usage, 18110 input and 56 output tokens. The observed balance movement was USD0.007108; delayed billing of earlier unknown-usage requests cannot be ruled out. The response was not executed, scored or merged into the task cohort.

This rules out a consistently malformed payload as the explanation for that particular request. It does not by itself prove that concurrency caused the old timeout: time-varying routing/provider conditions and cache state are confounders. No claim that the gateway or local network is universally healthy follows from one success.

At 19:04:56, the comparison resumed with two workers rather than four, under the unchanged USD100 account stop threshold. A separately recorded revision permits exactly one additional infrastructure-only attempt for the six already exhausted backend-task identities; all other tasks retain the default single infra retry, and valid correct/wrong records are never rerun. Runtime hashes, prior config and the exact exception list are retained in `runtime_revisions/concurrency2_r1`.

At 19:15, the coordinator and both task processes were confirmed live. One control request had eventually returned HTTP200 after 464.6 seconds, followed by several successful requests; the other task still awaited a simulator response. Thus two-worker operation had not yet established stable end-to-end throughput. The complete300 comparison and any claim of improvement remain unfinished.

Diagnostic evidence: `runs/bird_interact_20261027/recovered_stalled_second_request_r1` and `runs/bird_interact_20261027/serial_same_payload_probe_r1`. Payload hash equivalence is canonical JSON equivalence, not a claim about HTTP header bytes. The diagnostic output cannot count as an additional solved task.

At 19:18, two-worker continuation produced two additional valid outcomes using `service_wait_r2`: control/alien_2 passed P1 but failed P2; current/alien_4 failed both phases. The canonical readout now has five valid records per version, with P1=1 for each, P2=0 for control and P2=1 for current. Fourteen distinct backend-task identities have been scanned, including four still infrastructure-invalid identities; replacements of infra records do not inflate that count. Four tasks form a common-valid paired subset at this checkpoint, so no general improvement claim is supported yet. The coordinator and task processes remained live. The latest observed balance was USD146.154850.

## 19:45 Checkpoint

The coordinator and two task slots remained active. Eighteen distinct backend-task
identities had records: control had nine valid outcomes, current had eight valid
outcomes and one infrastructure-invalid outcome. Control had P1=1/P2=0; current
had P1=1/P2=1. These are partial counts, not final 300-task rates or evidence of
an overall gain. The newest jobs were control/alien_9 and current/alien_8.

The observed v4 account deduction was USD2.449518, with USD145.098180 remaining
at the latest read-only balance check. All retained failure and setup attempts
remain in accounting, including seven unknown-usage receipts; their usage is not
treated as zero. Two dispatched requests were still in flight at the snapshot.

Separate zero-model work corrected an overly strict SQL-repair duplicate check
in the development worktree, with 217 regression tests passing. All 140 frozen
preparation hashes were verified unchanged, and neither comparison arm was
silently upgraded. See `extraction_sql_repair_gate_20261027.md` for the eight
execution counterexamples and the limitations of this latent defect finding.

## Independent Statistics And HTTP200 Diagnostic

`experiments/bird_interact/report_comparison.py` now computes independent
read-only snapshots from the fixed manifest and append-only outcome journal.
It verifies both the 140 frozen preparation files and the separately audited
active runtime hashes. It retains first valid outcomes, reports later valid
duplicates without selecting their best score, distinguishes latest infra from
unstarted tasks, and compares only common-valid pairs. Mean/P50/P90 use observed
valid task latency; missing measurements are not zero. Input snapshots and
hashes are retained outside the running output directory. No model is called.

The 20:12 checkpoint is under
`runs/bird_interact_20261027/full300_readouts/checkpoint_20261027_2011`.
There were ten valid control outcomes and nine valid current outcomes, with
one and two infrastructure-invalid identities respectively. Nine tasks had
valid outcomes on both sides. Within valid outcomes, control had P1=1/P2=0
and current P1=1/P2=1. Current additionally had one accepted P1 in an
infrastructure-invalid task; that partial phase is shown separately and is
not called a completed valid pair. This explains why the live aggregate can
show P1=2 while the strict valid-outcome table shows P1=1. No score is erased
or promoted from a diagnostic, and the incomplete comparison remains open.

Both `alien_8` attempts had invalid initial action JSON. An exact-payload
one-request diagnostic captured a concrete HTTP200 incomplete-generation
placeholder instead of an action. See `extraction_bird_incomplete_response_20261027.md`.
The one probe has a separate ledger outside formal trials, but its short
observed account movement overlaps the v4 account window and must not be added
again. The live frozen runtime has not enabled the newly prepared opt-in
capture/detection flags mid-task. Old format failures without saved response
bodies remain unchanged rather than being retrospectively reclassified.

At 20:12, the two newly admitted task processes and coordinator were confirmed
live. The latest observed deduction was USD2.679830 and balance USD144.867868.
Long successful requests and 600-second read failures still occur even at two
workers; neither the serial success nor HTTP200 alone establishes stable
upstream service. Full regression coverage for the development changes is now
238 tests plus four subtests, with no additional cohort dispatch from tests.
