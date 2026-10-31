# Contract-first runtime probe: local repair and transport-unknown outcome

## What actually ran

The previous complete-task diagnostic never dispatched its contract-first arm.
This continuation therefore prepared one candidate-only Netflix task under the
standing inexpensive-diagnostic permission: at most20 shared actual requests,
observed USD1 stop-dispatch, USD50 reserve, no retries or cohort expansion.
It did not restart the failed old-route control or replace a formal result.

| Attempt | Actual requests | Outcome | Observed account decrease |
| --- | ---: | --- | ---: |
| contract_candidate_r1 |0 | Local action-container TypeError before HTTP | USD0 within its observation window |
| contract_candidate_r2 |3 |2 HTTP200 responses, then ReadTimeout90s | USD0.016532 |

The first error was ours: the real project loop passes an allowed-action name
set to `_request_action`; the new experimental code unpacked it as a mapping.
A previous isolated test had itself supplied a mapping and masked the real
interface. This did not affect the default proposal route or invalidate the
earlier17/62 formal result.

The fix keeps the original action-name set unchanged and edits only the public
message's action-description dictionary. A new test drives the actual
ModuleDbtGenerator task loop through write, real ExtractionEntry generation,
DBT action and finish; only model output and DBT execution are stubbed, with
HTTP explicitly blocked. It verifies the true action container, module entry,
no outer SQL draft and successful workspace write.

Revision2 was permitted only after checking the previous terminal report and
traceback proved zero requests and the exact local bug. Old evidence was not
deleted. A billable attempt cannot pass this repair gate.

The repaired candidate's first two project requests succeeded in29.11s and
37.94s. The third returned no HTTP status before90.06s and has unknown usage.
It had read public metadata and searched the project but had not invoked the
SQL module. Thus the new route's quality remains unmeasured: this is neither
a scored wrong answer nor evidence it improves correctness. No paid retry or
extra model call was made after the terminal outcome.

Known reported input/output/cached tokens were19127/195/42. Last observed
availability was USD194.442936. The unknown request's isolated charge cannot
be extracted from account movement; it is not assigned zero cost. The account
had also decreased USD0.023620 between the preceding diagnostic's final
snapshot and the zero-call attempt's initial snapshot. That interval is
unattributed, possibly delayed billing or other account activity, not a new
local request or proof of a leaked key.

## Stronger offline gate

Future preparation requires the real task-loop smoke test above in addition
to actual task/source/scorer preflight. Its test source is archived and hashed;
the successful smoke receipt is required before credentials or dispatch.
This closes the specific test-to-runtime interface gap rather than relabelling
the existing Entry-only preflight as complete runtime coverage.

`contract_candidate_offline_r3` passed both gates with zero API calls, and
contains no paid execution. The live source/manifest changes require a fresh
policy snapshot; neither previous paid directory can be resumed. Preparation
is not proof of quality or a new request to spend money.

The local TypeError and the transport ReadTimeout are distinct failures.
No invalid-token/quota HTTP response was observed. A timeout alone cannot
identify the gateway, model, network or a particular payload as the cause.

## Relation to the larger objective

Fresh formal evidence remains17 confirmed correct out of fixed62, with three
transport-unknown outcomes. The33% goal remains unachieved. There are no active
paid evaluation jobs and no new large-cohort authorization.

For future architectural work, [CHASE-SQL](https://arxiv.org/abs/2410.01943)
supports distinguishing genuinely different candidate generators from their
selection stage; its trained pairwise selector is not evidence that an ordinary
untuned judge will help our pipeline. Our prior blind selector failed to beat
the better single route, so more judges alone are not a supported next step.
[CHESS](https://arxiv.org/abs/2405.16755) motivates contextual retrieval and schema
selection. Neither paper's SQL benchmark results prove accuracy or latency on
this multi-model Spider2-DBT task cohort. These are design references, not claims
that our experimental mode implements either full system.

Final targeted regression:309 passed,1 Windows link-privilege skip,57.08s.
These tests made no API calls; whitespace checks passed apart from existing
line-ending warnings.
