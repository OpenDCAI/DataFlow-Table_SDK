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
