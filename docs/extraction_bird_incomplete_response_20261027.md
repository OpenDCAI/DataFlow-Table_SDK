# BIRD HTTP200 Incomplete-Generation Diagnostic

## Observed Failure

Both versions' closed `alien_8` attempts ended before any database action with
an invalid-JSON-action error. The current version made four requests; all had
HTTP200 and known usage, reporting 20 output tokens each. The former transport
did not retain response bodies or finish reasons. Therefore those historical
errors cannot retrospectively be assigned a precise upstream cause.

The current version's first request was reconstructed offline from the actual
frozen source. Its canonical JSON SHA256 exactly matches the original dispatch:
`d517c0fa92993e037b2f1c4fa5f59159610c5ce95313b6886ca0d88e62c57e82`.
No scoring input was added to the model prompt; no model was called during
reconstruction and original evidence hashes remained unchanged.

## One Real Request

A single separately journaled response diagnostic was then performed. It made
one request, without retry, SQL execution, official scoring or score replacement.

| Field | Observation |
| --- | --- |
| Request start | 2026-10-27 19:59:24 Hong Kong time |
| HTTP status | 200 |
| Reported model | claude-sonnet-5 |
| Elapsed HTTP time | 8.391 s |
| Input / output / cached tokens | 1550 / 20 / 0 |
| Finish reason | stop |
| Tool calls | 0 |
| Entire assistant content | 本次响应未能完整生成，请重试。 |
| Request ID | 9a9df5ec-d447-4233-a272-4b430d7a5a45 |
| Response body ID | msg_cc774ffae49f4d769b505f3091948df3 |

This reply is not a valid action, despite HTTP success and a `stop` finish.
It establishes a concrete upstream incomplete-generation placeholder in this
diagnostic, not a local JSON parser falsely rejecting a normal action. It does
not identify whether the gateway, its upstream adapter or its model backend
generated the template. It is not evidence of expired credentials or depleted
credit, and does not explain every long request or earlier wrong SQL answer.

The account moved by USD0.001320 during the short probe window, with a closing
observed balance of USD144.919098. BIRD was running concurrently on the same
account, so this movement is not an itemized price for the one probe. It is
already inside the main v4 account-observation window: do not add it again.
The probe has its own one-start/one-receipt known-usage ledger outside formal
task ledgers. No failure usage was treated as free.

## Prepared Common Harness Guard

The development runtime now has two explicit options, both **off by default**:
`capture_model_responses` and `detect_incomplete_responses`. Both agent and
simulator use the same options when a new audited runtime enables them.

Capture stores bounded redacted response evidence and its hash, not request
authorization headers. Detection recognizes only the exact observed one-choice
assistant template with `stop` and no tool calls. Ordinary prose, structured
actions quoting the phrase, truncation and genuine tool calls do not match.
Recognition raises one typed completion error, without silently retrying the
provider. The known billed usage is preserved. Completion errors are recorded
separately from HTTP errors and mark a future task as infrastructure-invalid;
a simulator completion error also blocks further agent dispatch in that task.

The live comparison's frozen runtime/source was **not** changed mid-task.
These options require an explicit audited deployment boundary before affecting
formal execution. A health check refuses to reuse a service whose diagnostic
options disagree with a requested future configuration. Neither the independent
probe nor this prototype reclassifies old valid results or rescues a score.

Evidence:
`runs/bird_interact_20261027/alien8_initial_request_reconstruction_r1` and
`runs/bird_interact_20261027/alien8_initial_response_probe_r1`.

## Audited Deployment At 20:32

The description above records the prototype's initial boundary. The common
guard was subsequently deployed to the existing fixed300 queue under
`runtime_revisions/response_capture_r1`, after the old coordinator had reached
its three-consecutive-infrastructure-failure circuit. Only that coordinator
was stopped for maintenance; the remaining task process was allowed to finish
and its terminal record was imported unchanged. No task was forcibly killed
for the update, and no valid wrong answer was selected for retry.

All 325 prior request starts had terminal receipts at deployment, with no
orphans or duplicates. Ten previous failure receipts have unknown usage and
remain charged/unknown rather than free. The exact circuit-stop receipt was
archived; auth/quota stops cannot be resolved through this deployment helper.
Original runtime files, hashes and config were backed up. All original frozen
Extraction sources remain unchanged. The only new config fields enable the
common capture/detection and identify the revision; the manifest, model,
20-call cap, output caps, official scorer, bird-coins, 1800-second task
watchdog, 600-second HTTP wait and two-worker schedule are unchanged.

The capture also records the response-header arrival time separately from
body completion. Future timeouts can therefore distinguish waiting before
headers from failure while reading a body; old requests lacking this evidence
are not retrospectively attributed. The known full-response template is
rejected once, without a formatting retry. Normal action JSON remains untouched.
An externally stopped task is distinguished from actual exhaustion of its
own 20 calls; original raw records are preserved with explicit audit metadata
if such a classification correction is needed.

Both frozen versions passed zero-model action-flow smoke checks. The combined
offline suite passed 246 tests and four subtests, including deployment refusal
for live workers, unmatched request receipts and non-maintenance auth stops.
The resumed coordinator and both service identities were checked live. Both
health responses reported the expected gateway host and both diagnostic flags
enabled. Several new formal calls have returned real schema/knowledge actions
with saved response bodies and known usage; this verifies the live logging
path, not that the full task workflow or upstream latency is now stable.

## Subsequent Transport Evidence And Explicit Continuation

The new capture did not establish stable transport. In the resumed formal
queue, control/alien_9 attempt02 lost a connection before response headers
after 147.547 seconds (`RemoteDisconnected`). Current/alien_M_1 attempt02's
first simulator request reached its 600.080-second read timeout, also without
response headers. Those are transport failures, not a local SQL execution or
JSON-decoding delay. The precise failing network/service hop remains unknown.
A read-only balance request also encountered a connection error.

The coordinator therefore stopped again at 2026-10-27 20:45:59 Hong Kong time.
All 340 dispatched requests had terminal receipts, with 13 unknown-usage
failures. There were no live evaluation processes after the stop. The existing
19 valid outcomes were retained; five task identities remained infra-invalid.
The queue was not continuing to generate charged requests while stopped.

The user reported that the earlier response request ID could not be located
in the teacher's backend. The two response identifiers must not be conflated:
the receipt records `9a9df5ec-d447-4233-a272-4b430d7a5a45`, whereas the response
body's `id` is `msg_cc774ffae49f4d769b505f3091948df3`. Whether either is the
backend's indexed transaction identifier is unverified. A failed lookup does
not invalidate the saved response bytes, but cannot identify which internal
component produced the fallback. No claim of a leaked key or exhausted credit
follows from this evidence.

At 2026-10-28 00:02, fresh read-only checks confirmed the current API host was
`39.96.222.203:3000`, path `/v1`, and the credential suffix `HHMr` matched the
user-supplied account (fingerprint prefix `10151a5eb0`). No plaintext credential
was printed or copied to evidence. The fresh balance was still USD144.668888;
PostgreSQL and both same-run services were healthy with capture/detection on.

Following the user's explicit continuation, the exact infrastructure circuit
receipt was archived in `runtime_revisions/circuit_resume_20261028_0004` and
the frozen coordinator resumed once. No model probe was added, no valid wrong
answer was retried, and no request or spending allowance was reset. The helper
refuses to clear auth/quota stops, live workers or unmatched request journals;
the normal finite task retries and original USD100 observed-stop/20-dollar
reserve continue to apply. Fresh quota health is not claimed to prove model
inference stability. The new coordinator launcher PID is 19748; its real Python
coordinator PID was verified as 24308 after startup.
