# BIRD Process-Local Network Trial

## What Was Observed

The explicit continuation at 00:03 on October 28 did not immediately restore
throughput. Windows agent calls returned, but both official simulator parser
requests from WSL reached 600-second read timeouts without HTTP headers. The
queue stopped again at 00:24:57 through its existing infrastructure circuit.
All 358 prior request starts had terminal receipts, including 17 unknown-usage
failures. Unknown usage is not free. No valid wrong result was retried.

Read-only network inspection showed the WSL default route to the API used
`198.18.0.1` via `eth0`, while the physical interface `eth3` had address
`10.54.37.147`. Pending simulator sockets had zero send queues and acknowledged
request bytes, but no HTTP headers. This is not proof that the origin server
processed the requests: acknowledgements can come from an intervening network
path. Windows, WSL-default and WSL-eth3 account GETs all returned HTTP200 in
approximately 0.11, 0.15 and 0.11 seconds. Therefore WSL was not simply offline.

## Exact-Request Diagnostic

The failed official simulator parser request for control/alien_M_1 was
reconstructed with the original official template, exact captured schema and
clarification question. Canonical payload SHA256 matched the failed dispatch:
`5dff1db3ba932e14389caf0ee71fd2c1ec4571ce01a0be08696190d8a5bf73d7`.
Reconstruction made zero model calls. This is privileged simulator context,
which can include reference information under the official protocol; it was
never passed to a solver or used to generate a task answer.

The diagnostic had a predeclared maximum of two real requests, no retry, no
SQL execution and no scoring. Both calls used the identical recovered payload.

| Observation | Result |
| --- | --- |
| Previous formal WSL-default request | Read timeout after 600.103 seconds, before HTTP headers |
| New Windows request | HTTP200, valid official parser action, 4.485 seconds |
| New WSL physical-device request | HTTP200, valid official parser action, 5.101 seconds |
| New request count | Exactly 2; both have known usage and matched receipts |
| Short diagnostic account-window movement | USD0.001616, overlapping formal work; not an itemized price or an amount to add again |

The initial diagnostic recognizer mistakenly expected the old descriptive
AMB/LOC/UNA labels, rather than the actual official
`labeled`/`unlabeled`/`unanswerable` function syntax. The valid Windows response
was reinterpreted offline without a replacement call. Original response bytes,
initial script and initial report remain preserved. Only the unused second
arm was then dispatched, within the original two-request maximum. Neither the
formal simulator nor its parser was changed by this diagnostic correction.

These observations support trying a different local path, not a claim that
Clash alone caused all failures. Time, cache state and upstream routing are
confounders. No additional calibration call was added to remove those
confounders, and the two-call diagnostic was not expanded.

## Common Runtime Trial

At the verified terminal boundary, `runtime_revisions/network_eth3_r1` backed
up the previous runtime, hashes, config and circuit receipt. Both service
processes were stopped only after their task processes and request ledgers
were closed. The new config binds only simulator HTTP sockets to `eth3`
through `SO_BINDTODEVICE`. Unprivileged binding was checked successfully.
No root privilege, global routing change, Clash shutdown or system proxy edit
was required. An absent or unsupported configured device fails explicitly,
rather than silently reverting to another path.

Both source versions get the same simulator transport. Solver/model prompts,
official simulator templates, output caps, model choice, fixed300 manifest,
20-agent-call cap, bird-coins, scorer, finite retry counts, two workers and
original account guards remain unchanged. No source algorithm was upgraded
mid-run. Existing correct and incorrect valid outcomes remain authoritative.

At 00:28 the coordinator resumed. Both health responses confirmed `eth3` and
the expected API host. New WSL socket observations showed physical-interface
addresses, and the formal receipts recorded `network_device=eth3`.

## First Complete Formal Pair

The following are genuine whole-task outcomes, not the diagnostic replies:

| alien_M_2 | Control52 | Current |
| --- | ---: | ---: |
| Official P1 | Pass | Pass |
| Official P2 | Pass | Pass |
| Task elapsed | 216.98 s | 77.13 s |
| Actual agent model calls | 6 | 5 |
| Agent + simulator request starts / receipts | 8 / 8 | 7 / 7 |
| Unknown usage / HTTP errors | 0 / 0 | 0 / 0 |

Current/alien_M_3 also completed with a valid official failure rather than an
infrastructure failure (172.75 seconds). Its two submitted queries did not
pass. It remains a real incorrect outcome; it is not replaced by a later
successful answer. A normal workflow is not synonymous with a correct answer.

The first complete pair demonstrates the real schema, user interaction,
submission, grading and cleanup path can work under the trial. It does not
establish universal network stability, a general latency advantage or an
overall accuracy gain. At 00:34 there were 11 valid outcomes per arm, ten
common-valid pairs and five latest infra-invalid identities. Within valid
outcomes: control P1=2/P2=1; current P1=2/P2=2. The full300 comparison remains
incomplete. The latest observed account deduction was USD3.346408, with
USD144.201290 remaining; it includes overlapping diagnostics already described.

The combined zero-model regression suite passed 269 tests and four subtests.
Independent reporting verified the unchanged 140 frozen preparation files and
the separately audited active runtime files.

## Evidence

- `runs/bird_interact_20261027/readonly_paths_20261028_0012/report.json`
- `runs/bird_interact_20261027/official_simulator_reconstruction_20261028_r1/recovery.json`
- `runs/bird_interact_20261027/simulator_path_probe_20261028_r1/continued_report.json`
- `runs/bird_interact_20261027/full300_paired_20261027_v4/runtime_revisions/network_eth3_r1`
- `runs/bird_interact_20261027/full300_readouts/checkpoint_20261028_0034/report.json`
- `runs/bird_interact_20261027/full300_readouts/regression_network_20261028.xml`
