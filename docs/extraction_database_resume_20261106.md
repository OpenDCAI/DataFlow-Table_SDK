# BIRD database recovery and R2 continuation, November 6

Docker Desktop Server became available again after the user's manual repair.
Its context initially reported zero images and containers. That did not describe
the PostgreSQL endpoint actually used by the WSL BIRD services.

Read-only checks against WSL localhost:55432 found the retained PostgreSQL14.12
cluster, system identifier7701269083202453542, created October27 08:57:17 UTC.
All18 reference template databases matched the table names and row counts in
the retained `runs/bird_interact_20261027/database_restoration.json`. No original
template was reimported, renamed or overwritten. Row-count equality is a structural
check, not a claim of an exhaustive row-by-row content hash.

The official image was pulled during diagnosis at digest
`sha256:1ae45d7aa5d64dd8eb82e4058f56b4b9625d5035b9b9dc0d2afa0295d9d3053c`.
The temporary container `bird_latest_our_pg_20261106` had a different cluster
identifier and was not used for evaluation. It was stopped by exact container
identity; its image and named volume were retained. The original WSL endpoint
remained reachable with its original cluster identifier after that stop.

The retained Ubuntu ADK environment is under the actual user's home
`/home/zhuyh/.venvs/bird-interact-adk`; it did not need package upgrades. The service
launcher already resolves HOME instead of relying on an assumed user name.

Fresh continuation:
`runs/latest_our_claude_repeats_20261105/replicate-02-bird-recovery02`.
It retains all130 valid R2 outcomes, including valid incorrect outcomes, and admits
only170 remaining tasks. The four interrupted fake tasks retain prior attempt1
so the single infrastructure retry limit is not reset. Fresh service ports are
10800/10900/11000/11100, with paired simulator ports one higher.

The official zero-model oracle preflight passed both phases of a Query task
(alien_1) and a Management task (alien_M_1) using the frozen scorer compatibility
layer. These oracle checks are not agent results and must never be counted as
model accuracy. The continuation uses the original product, model, prompts,
20-request policy and finite retries. One live task gates admission of the other
three workers. The cumulative100-dollar stop threshold and20-dollar reserve remain
unchanged pending the user's separate budget reply.

At06:18 HKT, fake_9 attempt2 had produced a new valid, incorrect outcome
(P1/P2 false,18 agent requests,335.22s). This is retained rather than retried for
quality. The startup gate then admitted all four workers. Observed agent and
simulator request/response model labels were claude-sonnet-5, with known usage
and no HTTP errors in the inspected receipts. This verifies local execution and
reported identities, not the provider's hidden model weights or future accuracy.

At06:54 HKT the unchanged cumulative100-dollar protection stopped new dispatch
and the coordinator drained normally. Final valid R2 outcomes are176/300, with
P1 33, P2 25 and reward sum30.6. The resumed segment has669 starts and669 receipts,
zero upstream HTTP errors, zero unknown-usage receipts and no orphaned attempts.
Four remaining records (mental_4/6/7/8) report local `Run stopped before upstream
dispatch` cancellations. Although the legacy scheduler labels them infra and
sets its consecutive-infrastructure circuit, the initiating parent stop marker
is the shared budget protection, not a provider outage. Preserve this distinction
without rewriting the original records. The valid46 newly completed tasks must
not be retried.

Fresh read-only quota at06:55 HKT showed cumulative campaign debit100.318226USD
and available454.016414USD. The small overrun reflects in-flight settlement before
the local dispatch guard, not a server-side hard spending cap. The previously
asked200-dollar amendment was still unconfirmed, so no further queue was admitted.

A read-only paired-prefix check used exactly the same176 valid task IDs in R1/R2:
P1 counts40/33 and P2 counts29/25, respectively. P1 changed in both directions
(18 R1-only wins,11 R2-only); P2 likewise(16/12). Paired mean latency was
93.59/148.62s. These are partial-run descriptive observations, not a full300-task
comparison or evidence identifying a gateway/model cause. No inference settings
were changed in response to these quality differences.
