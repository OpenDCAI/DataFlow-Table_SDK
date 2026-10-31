# Public worklist: fresh missing-output diagnostic

## What changed

The opt-in `public_worklist_first` strategy inventories the complete set of
missing models from public DBT metadata, generates them through the actual
ExtractionEntry, attempts materialization, then returns control to the ordinary
agent for verification and repair. It supplies requirements rather than a caller
SQL draft. Unsupported or failed bootstrap work falls back without resetting
the shared20 actual-HTTP budget. The ordinary product/default strategy is unchanged.

This targets a measured failure mode: the old Greenhouse run exhausted its
budget with only part of the required output implemented. It does not assume
all missing-output failures have this cause. Worklist dependency ordering is
still unverified, and an offline48/62 eligibility count is not a success count.

## Closed real-model evidence

One predeclared known-failure task, `greenhouse001`, ran once with no retry.
The runtime and full public inputs were frozen before execution. The model
received no reference rows, reference SQL or official score feedback.

| Measure | Observed result |
| --- | ---: |
| Official submissions / correct | 1 / 1 |
| ExtractionEntry model invocations | 3 |
| Actual HTTP starts / terminal records | 9 / 9 |
| HTTP errors / unknown usage / unfinished attempts | 0 / 0 / 0 |
| Input / output / cached-input tokens | 316556 / 11025 / 18470 |
| End-to-end task time | 1366.859 s |
| Observed account decrease during the diagnostic | USD0.264070 |
| Final observed balance, 2026-10-25 16:10:33 Hong Kong | USD192.223838 |

The three models were application, application history and job reports. The
first two initial native generations produced empty results; the existing
hybrid repair route produced nonempty outputs. The job report succeeded through
the native route. No benchmark-specific SQL patch or answer rewrite was applied.

Five HTTP requests belonged to native generation/repair, totaling393.030seconds.
Four outer-agent verification/finish requests totaled774.595seconds. In
particular, two successful responses took344.595 and389.065seconds. These spans
describe observed HTTP waiting, not independently attributed gateway queueing,
network latency or model compute. The new route reduces exploratory actions;
it has not demonstrated an acceptable interactive latency.

Both native and outer request guards were600seconds, not a new completion grace.
Shared20 requests, native8192 setting, no grace/retry, and1800-second task
infrastructure protection remained. The four verification requests were inside
the same budget. Runtime verification at completion passed.

## Scope of the result

This is a fresh failure-to-success diagnostic, not an isolated causal ablation
or a representative accuracy measurement. It does not replace any of the
fixed62 records. Formal validation remains17 confirmed correct over fixed62
(27.4%), including9 no-model-baseline successes and3 transport-unknown outcomes.
Neither30% nor33% has yet been established by this candidate on the cohort.

The next useful measurement is one prospective fixed62 validation, not more
posthoc success unions. It requires separate full-cohort spending consent.
The cohort queue now explicitly forwards generation mode and project strategy
in both offline and paid phases; previously it lacked these options and would
have silently used the old default strategy. Defaults remain proposal/agent.

The new preparation-only tool freezes product source, harness, experimental
planner/generator and public input hashes, then checks the actual Entry loop and
every task offline. It cannot load credentials or launch paid work. Proposed
measurement:4 workers, shared20/task, no retry, USD20 observed stop-dispatch,
USD50 account reserve. These are not provider-enforced billing caps.

The user subsequently authorized this fixed62 measurement via question
`call_d4c7afc055134e1e8c78d6b980154a5b`. The one-shot paid launcher validates all
offline receipts and source hashes before reading credentials. At the observed
spend/reserve stop, it also marks active trials to deny their next model request;
already-dispatched calls cannot be withdrawn. The original diagnostic consent
is not reused for the full cohort.

During the actual4-worker offline pass, Divvy's gold-against-itself comparison
timed out at360seconds. This is before model work, not a candidate failure.
One serial offline recheck is allowed only after the original queue closes,
with identical request/scoring settings and all original evidence retained.
A failed recheck blocks paid launch. The launcher cannot silently skip a task,
repeat paid work or reuse a spent authorization. Launch/recovery policy tests
passed25 tests in1.65seconds; the wider focused regression passed118 tests.

### Offline gate correction before paid launch

The unchanged360-second serial recheck also timed out. R1 and its recheck are
terminal and never loaded paid credentials or spent the full-cohort grant.
Divvy's two compared reference relations contain426887 and413689 rows. The
official implementation repeatedly sorts and compares Python column vectors;
the self-test is local CPU work, not a gateway request.

R2 separates the OFFLINE gold-against-itself timeout900seconds from the
candidate scorer360seconds. Model requests remain600seconds, shared20, no
grace/retry, and the1800-second paid task watchdog is unchanged. No matcher,
comparison tolerance, model input, candidate score or SQL policy is changed.
The parent preflight watchdog includes the longer self-test allowance so it
cannot kill that check earlier. All receipts explicitly freeze this distinction.
Defaults for other callers still inherit the original scorer timeout.

Because harness hashes changed, R2 recomputes the fixed62 offline gates rather
than relabelling R1 receipts. It automatically enters the authorized one-shot
paid measurement only if every gate passes. A consent marker shared across run
directories prevents spending the same1240-call grant in both R1 and R2.
Current wider regression passed133 tests in16.43seconds; the final launcher
suite including cross-directory consent reuse refusal passed10 tests.

## Accounting

The initial diagnostic balance wasUSD192.487908. The movementUSD0.018058 from
the preceding trial's final snapshot to that initial snapshot is unattributed,
not silently assigned to a local request or treated as evidence of key leakage.
The closed trial's own observed decrease isUSD0.264070.

Refreshed cumulative accounting contains3312 starts/3312 terminal records,
zero unfinished attempts,13 historical HTTP errors/unknown usages,69196137 known
input tokens,2717029 output tokens and12572619 cached-input tokens. The historical
observedUSD64.012030 spans multiple days; it is not today's cost or a reconciled
per-request bill. No additional model calls were made for cohort preparation.

## Evidence

- `runs/spider33_20261025/greenhouse_worklist_first_one_r1/paid_execution/report.json`
- `runs/spider33_20261025/greenhouse_worklist_first_one_r1/trials/contract_first/summary.json`
- `runs/spider33_20261025/greenhouse_worklist_first_one_r1/runtime.zip`
- `runs/spider33_20261022/cumulative_accounting.json`
- `experiments/spider33/prepare_worklist_validation.py`
- `experiments/spider33/test_worklist_validation.py`
