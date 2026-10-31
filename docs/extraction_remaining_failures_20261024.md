# Remaining Failure Audit

## Measured Facts

This offline audit covers all 41 unsuccessful tasks in the fixed public-policy
replay. It reads saved decisions, module receipts and candidate catalogs; it
does not read reference SQL/data, change answers or make API requests.

| Observation | Tasks |
| --- | ---: |
| Submitted but officially incorrect | 35 |
| Submitted incorrect, every module invocation reported success | 29 |
| Submitted incorrect, at least one module invocation failed | 6 |
| Submitted incorrect, shared 20-request budget exhausted | 8 |
| No submission, shared 20-request budget exhausted | 6 |
| Observed source-bridge roundtrip mismatch | 0 |
| Unknown source-bridge roundtrip check | 0 |
| Captured public source marked unavailable | 0 |
| Submitted incorrect, at least one publicly declared relation absent | 7 |

The six non-submissions are all verified agent failures. Four had no successful
module invocation; Airbnb and F1 001 did produce successful module SQL but did
not deliver a candidate database. Their first SQL edits occurred at shared
request positions 6 and 4 respectively. The other first-edit positions were 5,
10, 7 and 2. Thus exploration-only procrastination is not a sufficient universal
explanation; module failures and subsequent materialization also matter.

All six reached 20 shared requests. This does not identify a wall-clock timeout,
transport outage or an individual SQL error as the cause. Successful module
execution only establishes executable SQL, not semantic correctness of the
whole DBT task. Source-bridge receipts establish recorded roundtrip equality,
not that the model chose the correct business inputs or population.

The seven absent-public-relation cases are F1 002, HubSpot, Inzight, Marketo,
Pendo, Xero New 001 and Zuora. Some public declarations may be optional or not
part of the task's requested outputs. Absence is a diagnostic observation, not
authority to demand additional tables or change a score.

## Next Decision

No new constraint, retry or default strategy is promoted from these counts.
The already prepared version contains previously verified generic fixes; its
fresh fixed-62 evaluation is needed before assuming the archived failure
patterns persist. The offline gate passed all 62 tasks with 20 shared requests
and an unchanged official grader under a 360-second local grading guard.

The replay's 21/62 is not a new full model score. Neither additional silent
retries nor merging future diagnostic successes into it is allowed. Full paid
validation awaits the explicit budget decision; no model job is running.

Audit evidence:
`runs/spider33_20261024/remaining_failure_audit_r1/report.json`.
All recorded inputs and candidate hashes were unchanged during observation.
Additional model requests and API cost: **0 / $0**.
