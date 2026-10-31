# Ordering-Context Validation: Closed Readout

## Quality

The fixed62 ordering-context validation and its single declared
infrastructure-only recovery pass have closed. No valid wrong answer was
retried or replaced by a better historical answer.

| Measure | Result |
| --- | ---: |
| Fixed tasks | 62 |
| Valid outcomes | 53 |
| Valid submitted candidates | 50 |
| Officially correct | 20 |
| Conservative fixed-set accuracy | 20/62 = 32.3% |
| Remaining infrastructure failures | 9 |
| Common-valid tasks with prior closed baseline | 46 |
| Prior baseline correct on the common set | 17/46 = 37.0% |
| Current version correct on the common set | 18/46 = 39.1% |

This is a one-task net gain on the common-valid set, not a statistically
established general improvement. Twenty is still below 21/62 (33.9%), the
smallest integer score exceeding the 33% fixed-set target.

Compared with the prior closed 18/62 result, the absolute score increased to
20/62 partly because previously unscored cases now have valid outcomes. Do not
attribute the full two-task increase to new SQL reasoning. On common-valid
cases, Airport and Twilio are newly correct, while Lever regressed.

## Mechanisms

| Delivery mechanism | Valid tasks | Correct |
| --- | ---: | ---: |
| Model-driven SQL workflow | 45 | 12 |
| Original provided database reuse | 6 | 6 |
| Original provided relation completion | 2 | 2 |

The eight reuse/completion successes are separated from model-driven SQL
successes. They are allowed public inputs, not hidden answers or generated
answers collected from earlier runs. The mechanisms table must accompany
claims about actual SQL-reasoning capability.

## Infrastructure and Cost

All 18 selected infrastructure cases were attempted once. Nine became valid
outcomes; the other nine ended with one connection reset and eight HTTP 503
responses explicitly reporting `system_cpu_overloaded`. No further automatic
retries were started, and no valid wrong answer was retried.

The recovery used 155 real requests with 155 terminal receipts, no unmatched
IDs or duplicates, and at most 20 requests in any task. Nine receipts have
unknown token usage; unknown usage is not treated as free.

| Cost window | Observed account movement |
| --- | ---: |
| Original closed ordering scan | USD17.478648 |
| One infrastructure recovery pass | USD3.275994 |
| These two windows combined | USD20.754642 |

The recovery opened at USD151.827122 and closed at USD148.551128. The USD5
recovery stop threshold was not reached. The intervening negative field-index
diagnostic and the later metadata-fragment diagnostic are separate cost windows;
they are not silently added to the original USD20 scan allowance. Account
movement is not an independently reconciled per-request invoice.

## Follow-Up Boundary

The compatible-metadata-fragment repair is **not** included in these results.
Its separate off/on Airbnb diagnostic starts only after this recovery and its
accounting close. It has a shared20 request limit per arm, zero grace, a USD2
observed stop-dispatch threshold and no automatic retry/expansion. A single
diagnostic win will not be patched into this fixed62 score.

The BIRD-SQL comparison remains unchanged: both versions pass 16/31 common-valid
questions. Its USD0.507564 cost window is separate from the Spider windows.

## Evidence

- Canonical quality and mechanism breakdown:
  `runs/spider33_20261027/ordering_fixed62_infra_once_r1/combined_report.json`.
- Original cohort and finite recovery selection: `base_cohort.json`, `jobs.json`
  and `plan.json` in that same directory.
- Closing account observation: `paid_controller/pilot_accounting.json`.
- Independent closed request-ID/count check: `closed_ledger_audit.json`.
- Immutable raw per-task records, model request snapshots and all failed
  attempts: `paid_controller/<task>__enhanced/trial/`.
- Original scan's closed request audit:
  `runs/spider33_20261026/ordering_fixed62_r3_unstarted_r2/closed_ledger_audit.json`.
