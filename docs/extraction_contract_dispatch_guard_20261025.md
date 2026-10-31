# Contract delegation probe and synchronous dispatch protection

## Question and selection before dispatch

The preceding Shopify context comparison stopped before SQL generation. Its
seventh request had no response, so we cannot assert that the timed-out request
was writing a draft. Removing the outer SQL draft is an architecture hypothesis,
not a proven diagnosis of those network delays.

Shopify's public discount contract declares `price_rule_id` twice. Existing
contract-first eligibility correctly refuses a non-unique output interface and
requests an explicit-proposal fallback. No benchmark input or eligibility rule
was changed to make it pass. Asana001 was fixed as the next known-failure
diagnostic because both relevant public output interfaces are unambiguous:
ten team columns and nine user columns.

The new single-task configuration retains actual ExtractionEntry, all original
sources, retrieved public model/column context, initial provided-input snapshots,
shared20 actual HTTP requests, zero grace, zero transport retry, native8192,
180-second request timeouts, USD1 observed stop and USD50 reserve. The outer
planner supplies model paths, scoped intent and optional public dependency names
without a SQL proposal. This is one candidate feasibility experiment, not an
isolated context ablation or a fresh cohort validation.

Preflight and the real task-loop test both passed before credentials were used.
The task-loop test covers both proposal and contract-first modes with blocked
HTTP, checks that public columns reach the planner and that the real Entry
receives no SQL draft in contract-first mode. All runtime sources were archived.

## Actual closed run

The controller is terminal (`stopped_without_expansion`, runtime unchanged at
finish). Eight upstream requests have eight terminal records, none unfinished:

- Seven HTTP200 responses with known usage; one read request took156.32seconds.
- One native SQL-generation request timed out after180.052seconds.
- Zero generated SQL files, submissions or newly correct tasks.

The outer planner selected `models/asana__user.sql` with scoped intent and no
draft. Actual module invocation therefore occurred, unlike the previous Shopify
probe. Its first native request started at2026-10-25 14:45:24 Hong Kong time,
contained75724 message characters and requested native8192. It returned no HTTP
status. Local attempt ID: `21f05c043e2248b084af99adeba5a618`; this is not a gateway
request ID because no response supplied one. The request timeout does not prove
whether the network, gateway or upstream model caused the delay.

The eight request intervals do not overlap. Their measured HTTP time totals
431.537seconds out of447.407seconds of controller job time (96.45%); the remainder
is15.870seconds, including local work and controller overhead. A read-file action
response itself took156.322seconds. This locates the dominant wait outside local
SQL computation, but does not distinguish network time, gateway queueing or
model inference. It does not show that prompt changes can solve those delays.

The saved record contains two module invocations, not two dispatched SQL calls:
the first timed out and the later invocation was locally stopped. There was an
avoidable outer planning request between them. The old asynchronous parent only
noticed the error after the nested module had returned; the caller dispatched
another request before the stop file appeared. That request took13.29seconds.
The final local HTTP400 cancellation also caused an `agent_failure` record even
though transport failure initiated the stop. Preserve the original evidence;
it is not a valid model-quality failure or a zero-accuracy measurement.

## Synchronous protection repair

The request journal now offers an opt-in `stop_on_transport_error` policy. The
isolated Spider trial enables it for both profiles. At a non200 response,
unknown usage or transport exception, it writes the terminal usage event and
publishes a stop marker before returning control to a module or outer planner.
An in-process latch preserves the originating attempt/error even if the parent
later updates the stop marker.

A later model request returns a local503 cancellation carrying the original
failure receipt. It is logged separately as a local cancellation, not as a new
upstream request, fabricated provider error or zero-token response. The budget
wrapper does not increment actual model steps for it. The existing classifier
therefore preserves infrastructure attribution instead of interpreting this
guard-induced cancellation as model inability. Quota reads and unrelated
endpoints are not blocked. Already dispatched concurrent requests cannot be
retroactively cancelled by this policy.

The policy is explicit in the frozen preflight configuration and must match
before paid execution. The original development runner defaults to its previous
behavior; no global change to product retries or ordinary SQL-error recovery is
introduced. This repair does not solve network latency or improve SQL answers.

Offline regressions simulate a nested failure followed immediately by a caller
request, without a parent monitor. For timeout, HTTP error and unknown usage,
only one upstream request and one budget step are recorded; the attempted
follow-up is local. Separate tests cover normal successful calls, manual stops,
quota reads and compatibility when the feature is off. No paid retry was used
to validate this protection.

## Accounting and status

Known usage:113024 input,590 output,17857 cached input; the timeout's token usage
is unknown and not counted as free. Observed diagnostic window movement was
USD0.109116 (USD192.997106 toUSD192.887990). There was a separateUSD0.032912
movement since the previous trial's final balance and before this initial
snapshot; it is unattributed, possibly delayed billing or other activity, not a
fabricated local request or proof of credential leakage.

Cumulative ledger:3283 starts/3283 terminal, zero unfinished,13 historical HTTP
errors/unknown usages, known input68435290/output2686787/cached12509268. The
multi-day observed USD63.347878 movement is not this diagnostic's cost or a
reconciled per-request invoice. No more paid requests were dispatched after this
run. Formal fresh validation remains17 confirmed correct over fixed62, with
three original transport-unknown outcomes; >=33% remains unverified.

## Evidence

Current-source verification:122 focused tests passed in42.10seconds, zero APIs.
The protected offline preparationR1 exposed a missing transport-policy field in
the exported preflight report. No paid execution was attempted. Both model and
provided-input preflight branches now export it, and the parent rejects an absent
or altered receipt before credentials/API work. Independent protected preflightR2
passed with the explicit synchronous policy and zero model requests. Original
R1 evidence is retained, not overwritten. Diffcheck passed except existing
LF/CRLF warnings. No paid process or automatic retry is active.

- `runs/spider33_20261025/public_interface_asana_one_r1/`
- `runs/spider33_20261025/public_interface_asana_protected_preflight_r1/` (offline missing-policy evidence)
- `runs/spider33_20261025/public_interface_asana_protected_preflight_r2/` (current-source offline gate)
- `experiments/spider33/run_contract_pair.py --interface-asana-one`
- `packages/tableflow-bench/extraction/tests/test_extraction_runtime_audit.py`
- `packages/tableflow-bench/extraction/tests/test_context_retrieval.py`
- `runs/spider33_20261022/cumulative_accounting.json`
