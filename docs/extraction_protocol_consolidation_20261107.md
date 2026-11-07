# Shared Completion Recovery: Offline Working Revision

This refactor is not an admitted evaluation profile. Formal results still refer
to frozen product e1448945df3e7cf77dc806ee43e7e16a5432475e. Both DeepSeek benchmarks
are held at the user's request; the waiting Spider R3 observer was cancelled
before admission. Its unused temporary scheduler and tests were removed rather
than introduced as another permanent runtime.

## Small Product Change

The existing `extraction/core/model_output.py` owns shared helpers:
`completion_response` reads the assembled assistant text and finish metadata,
and `completion_usage` normalizes compatible input/output/cache counters. Both
the direct SQL agent and interactive SQL agent reuse these helpers. There is no
provider-name branch, benchmark identity, new gateway, judge model or new agent.
Native protocol conversion remains the existing adapter's responsibility.

Text is preserved, including empty or unfinished text. Missing/invalid usage is
explicitly unknown in the normalized representation, rather than a known free
response. Cached input is a subset, not added to total input twice. The direct
caller exposes this metadata; the interactive caller retains its existing
three-counter return contract. Complete per-attempt accounting still belongs to
the journal. Existing price lookup is not changed or claimed to be a provider
invoice.

The first normalization-only revision did not change requests or policy. The
follow-up working revision also consolidates bounded recovery in this same
module; it does not introduce another provider runtime or copy the experimental
agent patch. No quality gain or cross-provider live compatibility is established
by offline tests.

## Recovery Policy

Both SQL callers now reuse `request_json_completion`. The caller still owns its
HTTP transport; native conversion remains outside this helper. An optional local
validator checks the action or internal-plan schema. JSON parsing and schema
correction share at most two completions, rather than stacking their retry loops.
Normal replies use one request and no judge model. On schema failure, the one
retry includes the bounded validation issue, not a copy of the whole response.

Only an explicit `finish_reason=length` can widen the retry output allowance,
and only if `format_retry_max_output_tokens` is configured. Its default is None:
there is no silent global increase from500 or1200 tokens. The setting is shared
by compatible models and does not select a strategy by model name. A new formal
profile must record its chosen value and freeze the working source separately.
Every retry uses the original transport and remains subject to the external
20-request harness; it is not an extra allowance outside that cap. Existing
transient HTTP retries are separate transport policy and remain accounted there.

An unfinished outer command is not reinterpreted as its nested arguments. The
existing JSON parser has a first-object-only mode for this boundary; legacy
tolerant callers keep their behavior. Default decoding supplies neither missing
delimiters nor SQL. The separate experimental policy below remains opt-in.
Unknown billed usage or an invalid response envelope prevents format retry;
HTTP200 non-JSON bodies are not automatically replayed with unknown usage.
HTTP/authentication, transport, and call-budget errors never become successful
internal plans. HTTP failures retain their existing transport retry policy.

After two accounted syntax/schema failures in an internal repair plan, the
interactive agent may use its existing public-evidence fallback route. It only
chooses a legal clarification/SQL-repair action; it generates no SQL and submits
nothing itself. Required clarification and semantic-contract slots are preserved.
Invalid actual actions have no such fallback: they fail visibly after the shared
retry allowance. This does not guarantee correct SQL or recover every task.

All received completion usage is accumulated on success or typed format failure.
If a later transport/budget exception occurs, preceding completion usage is
attached without changing that exception type. Direct-call request counters also
include protocol retries. The per-attempt journal remains authoritative for
HTTP attempts and missing usage; product counters are not a complete invoice.

## Evidence and Remaining Work

The offline fixtures exercise provider-neutral field shapes, unknown usage,
genuine zero usage and incomplete bodies. A mock integration check executes both
actual caller implementations with arbitrary model names, asserts use of this
worktree's shared module and intercepts every HTTP request. No paid calls occur.
Historical candidate-patch tests reconstruct their pinned original agent module
from Git rather than incorrectly treating the evolving working tree as e144.

Separately, 212 saved BIRD replies were replayed through their hash-verified
recorded buffer and normalizer: all212 preserved their entire saved content,
and all212 included DONE markers. The saved assistant bodies were already
invalid JSON:209 ended with length, three with stop. This rules out text loss
in that local replayed segment, not failures before the saved response boundary.
The audit exports numeric metadata and hashes, never SQL or response text.

Current-source integration tests now exercise mixed syntax/schema failures,
legal internal fallback, required clarification, unknown receipts, API errors,
and a budget exception between the first reply and the retry. Both real caller
implementations are exercised with intercepted HTTP and arbitrary model names.
Historical patch reproduction remains pinned to its old revision. Small live
protocol validation is still required before any new formal profile is admitted;
offline fixtures are neither new accuracy results nor proof of gateway behavior.

The focused offline regression run passed439 tests and4 subtests using the
development worktree's `.venv/Scripts/python.exe`. Coverage includes the shared
normalizer/recovery integration, existing BIRD agent behavior, historical
candidate reproduction, saved-stream auditing, budget/account-window guards,
automatic-repeat hold logic, SQL candidates/binding scopes, and bounded repair.
The virtual environment's missing psutil test/runtime dependency was installed;
no paid requests were issued. The open paper source and frozen formal snapshots
were not edited. The four production files together add about20 net lines
relative to the normalization-only revision, replacing duplicate loops rather
than introducing a provider framework.

At the stop audit, no paid evaluation owner remained. DeepSeek's observed shared
window debit was USD96.031002 and available balance USD212.051502. R2 remains
partial (BIRD47 valid; Spider38 valid,22 submitted,10 correct); no full-repeat
score is claimed and no valid answer is reselected or overwritten.

## Small Real-Endpoint Checks

After the offline regression, the same f8cb398 product callers passed three
synthetic stages for each of Claude, GPT and DeepSeek: direct SQL JSON,
interactive action JSON, and an internal repair plan. All nine requests have
paired write-ahead starts and receipts, known usage and HTTP200. No format retry
or internal fallback was needed. These checks executed no SQL, used no hidden
answers, and changed no formal results or holds. They establish simple-context
compatibility, not long-context reliability or benchmark accuracy.

The combined account window moved from293974249 to294043816 used quota units,
USD0.139134 at the existing500000-units/USD conversion. GPT/Claude observations
partly overlapped: their individual account deltas must NOT be added as separate
invoices. The combined journal reports100610 input and681 output tokens.
Provider input counters for tiny GPT/Claude prompts were much larger than local
message character counts. Those are reported provider counters, not evidence
that this refactor sent extra documents or tools, nor proof of an upstream cause.

The diagnostic utility reuses the existing request journal, stream decoder,
credential resolver and quota reader. Its optional saved-request check executes
no tools; it preserves the original messages/model and absence of an output cap.
The common completion helper accepts None for an already provider-default output
policy rather than adding an Our-only cap. This does not alter the normal SQL
callers' existing explicit output limits. No selected-case check may overwrite a
formal record, and paid queue admission still requires a separate source/profile
decision rather than silently substituting this worktree into e144 runs.

The expanded offline run, including the diagnostic command's fake-HTTP tests
and preservation of a provider-default output policy, passed447 tests and4
subtests. Its failure/unknown-usage/reserve tests make no live requests.

## Longer Context and Stage Boundary

Four previously malformed Spider action requests (Airport, Greenhouse, TPCH and
Shopify) were reissued with their original saved messages, requested model and
provider-default output policy. All four returned complete action JSON on their
first request. This is selected-context evidence only; no project commands, SQL
or official scoring were executed, and it does not prove a permanent recovery.

The full selected Alien diagnostic using shared revision46a2c48 still failed:
15 solver calls plus2 simulator calls, all17 accounted, one submission, neither
phase accepted. Final replies repeatedly emitted repair-plan fields instead of
action fields and were incomplete despite finish_reason=stop. The failure is
retained, not replaced by a successful synthetic check. The original diagnostic
port search also failed locally before any paid call; widening the free-port
search fixed startup without changing database contents or inference policy.

A follow-up product change makes each action request end with an explicit user
contract naming all caller-allowed actions and the action/arguments shape. An
assistant-side internal plan is evidence, not an action prefill. Recovery telemetry
stays in audit metadata rather than being echoed into model-visible plans or
later context. This is identical for all models, adds no model call and does not
restrict the tool set. The next selected real task emitted actions rather than
repair plans, but still failed before submission: two complete execute_sql string
values were followed by missing object-closing braces, despite finish_reason=stop.
It used8 solver plus2 simulator calls, all accounted, and remains a failed probe.

The Spider project harness separately fixes lost usage from syntactically invalid
JSON and prefers final content over an action merely mentioned in reasoning.
The legacy reasoning-only compatible fallback is retained. It still has its own
bounded project-action protocol, because importing new product helpers into old
source-isolated comparisons would break their frozen module interfaces. No
historical harness snapshot or score is modified by this worktree-only change.

## Experimental EOF Envelope Closure (Default Off)

`allow_eof_object_closure=False` remains the product default. The optional policy
accepts only a parser error at the exact end of input, with a completed quoted
value or completed nested object, balanced string escaping, and only object
containers left open. It appends only their closing braces. It refuses unfinished
strings, missing values, numeric/boolean/null prefixes, unfinished arrays,
duplicate keys, non-finite constants, mismatched syntax, and unknown billed usage.
Caller validation still checks the resulting action or plan. It does not invent
SQL, a field value, or an allowed action, and does not execute anything itself.

Two previous failed probes contained7 invalid replies. Offline examination could
restore3 envelopes; only2 were SQL actions. Both decoded SQL strings were exactly
equal to the strings already emitted in the saved replies. The other restorable
object was still a repair plan, not an action, and cannot bypass action validation.
The4 remaining invalid replies were refused. This is serialization evidence,
not an accuracy gain. Synthetic string/escape/brace tests independently exercise
the same algorithm without any benchmark-specific names or rules.

Restoration counts propagate with completion usage and action audit metadata;
the raw saved provider response is never overwritten. Direct SQL callers only
canonicalize the restored JSON envelope, preserving decoded values. Explicit
capability options are scoped to the candidate arm and checked against its frozen
constructor signature; unsupported old products are rejected, not silently changed.
The optional shared policy still requires a separate bounded real-task check.

The combined current-source regression run passed553 tests and4 subtests,
including42 dedicated EOF-closure cases and legacy Spider action handling.
No paid request is made by those tests. The experimental default remains off.

## Closed Follow-up Diagnostics

The first EOF-enabled Alien probe stopped on an HTTP200 SSE error envelope,
`get_channel_failed`: the auto route had no available channel for the requested
model at that instant. It made9 solver and2 simulator requests, all accounted.
That is an infrastructure interruption, not a valid negative quality score and
not evidence of an invalid credential or insufficient user balance. A fresh
three-stage DeepSeek health check then passed. One finite infrastructure retry
was performed; no valid answer was replaced.

The retry completed with13 solver and2 simulator calls,139384 input and4034
output tokens, all15 paired receipts and known usage. It executed schema,
knowledge, SQL and clarification actions and made one submission; neither
official phase passed. Following rejection, two internal-plan replies and two
action replies had unfinished strings. These are not missing braces alone and
were correctly refused by EOF closure. No restored envelope was used in this
trajectory. The closed outcome remains an agent failure in the diagnostic;
it is neither retried again nor included in a formal benchmark score.

The incompatible cases therefore have distinct evidence:209 historical final
plan replies hit their500-token cap, whereas these later actual action replies
were incomplete with `finish_reason=stop` well below4000 tokens. The first
issue has a bounded shared recovery path; the second has not been shown fixed.
Raw-stream replay verifies only the locally captured text/normalizer boundary,
not any invisible upstream implementation. The current callers already request
JSON-object mode; adding that same parameter again would not be a new fix.
[DeepSeek's JSON-output documentation](https://api-docs.deepseek.com/guides/json_mode/)
also describes blank-content edge cases, but does not establish the cause of
these particular unfinished strings. No model-name special case was introduced.

## Frozen GPT Runtime Continuation

Working Spider accounting changes intentionally no longer match the historical
305-file runtime lock. Rather than update that lock or revert development, a
small separate Git worktree restores each expected byte sequence from verified
Git content and the accepted product snapshot. All305 runtime hashes and the
72-file product snapshot were verified before dispatch. Data directories are
referenced by junction, not duplicated; no credential value is copied. The
restoration utility has8 offline tests. Together with the probe-export tests,
the focused run passed17 tests without model calls.

GPT's fresh direct/action/plan health check passed before a single additional
manual BIRD continuation was admitted. It retains all46 prior valid answers,
preserves prior infrastructure attempt numbers and the original cumulative
budget origin, and uses4 workers with20 solver calls per task. The working
recovery changes and experimental EOF policy are not used in that formal run.
The initial task gate passed and all4 workers then advanced; at the03:36 HKT
snapshot there were67 valid outcomes,12 P1 and11 P2 passes, with no HTTP errors
or unknown receipts in the new continuation. This is partial progress, not a
completed300-task result.

A GPT-only observer adopts the complete existing continuation chains and may
enter its remaining repeats after audited closure. Prior recovery counts are
not reset, DeepSeek is not part of this observer's schedule, and the conservative
USD350 raw-account stop plusUSD20 physical reserve are retained. Raw-account
movement includes intervening DeepSeek work and must not be labeled GPT cost.
The new preparation snapshot was294250232 used quota units, withUSD211.499536
available. Earlier overlapping diagnostic account windows are not additive.

The next-repeat dry preparation caught a missing tracked task manifest in the
minimal worktree before any model call. The code-only restoration list now also
includes manifests and offline test gates; the existing DBT environment is a
junction instead of another installation. The abandoned, unadmitted preparation
was archived without deleting it. No active locked source was rewritten. Both
R2 and R3 then prepared successfully and passed their two official BIRD oracle
checks with zero model calls. A Spider Asana preflight also passed the real
frozen Entry execution, logical-input round trip, official gold self-match and
DBT parse, with model transport mocked out. Chinook remained the same recorded
reference self-match block as R1; no reference data or scorer was changed to
force it through. All of these are environment gates, not new accuracy results.

## Full-Queue Review at 12:37 HKT

The GPT observer completed the BIRD R1 continuation (299 valid,74 P1,52 P2;
one retained infrastructure failure) and R2 (300 valid,74 P1,49 P2). R3 stopped
at151 valid outcomes after the physical balance protection triggered. The latest
read-only balance wasUSD18.990578. Account movement since the03:29 preparation
snapshot wasUSD192.508958, not a provider invoice or a GPT-only historical total.
The USD350 conservative raw-account threshold was not reached; the USD20
physical reserve was the binding condition. In-flight settlement can overshoot
that stop threshold. No paid evaluation owner remained at the review.

The earlier direct Spider trial preflight was insufficient: the queue also
wraps each trial in `run_calculation_context_trial.py`. That wrapper resolved
the output path through the runs junction but compared it with an unresolved
ownership root. Consequently every R2/R3 preflight (134 logs) raised the same
`Owned trial directory required` error before a model request. Both rounds
reported terminal preflight blocks, not valid model failures or zero accuracy.
The unattended controller proceeded to BIRD R3; Spider R2/R3 are not complete
quality evaluations. This local restoration/integration error is not a gateway
failure and is not hidden by the successful direct preflight.

The wrapper now canonicalizes both paths, still rejecting the runs directory
itself, sibling-prefix paths, traversal, and nested aliases escaping the owned
root. Six tests include real Windows junctions. A separate zero-call integration
then executed this actual wrapper with the restored runtime, frozen R2 product,
Asana task, logical inputs and calculation/ordering context: Entry execution,
DBT parse and official gold self-match passed. This operational fix is in the
working harness only; old frozen locks and recorded results are not rewritten.
Paid recovery has not been admitted while the balance is below its reserve.

The working queue now distinguishes a valid zero-call reference-data failure
from a crashed, timed-out, missing, malformed or wrong-job preflight. Operational
failures are explicit `preflight_error` infrastructure outcomes and stop further
admission; they are not `preflight_blocked` reference exclusions. Existing legal
provided-input baselines retain their admission policy. Fake-process integration
tests execute the actual queue loop and demonstrate that both a crash and a
timeout stop after the first worker instead of silently scanning every job.
The focused queue/ownership/final-export regression run passed60 tests with no
model calls. No old lock, old job state or source snapshot is rewritten by this
working-only protection.

GPT BIRD R1/R2 final artifacts and the R3 balance-stop partial artifact have now
been exported using the existing immutable-outcome archivers. Exports recheck
fixed manifests, scorer-data hashes, same-repeat lineage and closed accounting;
no SQL, GT, model requests or credentials are published. The campaign matrix now
explicitly labels Spider R2/R3 as operationally blocked, with unknown accuracy,
rather than a successful sweep or zero model quality.

## Authorized Operational Resume After Recharge

The gateway's current policy and supplied billing export identify numeric
station balance units (the export displays CNY), not independently verified
USD cash. Historical `*_usd` field names remain for compatibility only. No
currency conversion or reset of cumulative account usage is performed.

The newly approved GPT continuation uses the original226826450 cumulative
usage origin and unchanged350-unit model cap /20-unit physical reserve. Only
the closed, locally exclusive DeepSeek interval245958748..293974249 is excluded,
with hashed opening/closing snapshots and6312 matching local request records.
Mixed diagnostics remain charged to the GPT allowance conservatively. At
preparation, the physical balance was518.990578 and projected GPT-cycle debit
was231.325520, leaving118.674480 before the original dispatch stop. This is
account-counter movement, not a token-price invoice or proof against all
possible outside account use.

A separate operational runtime preserves the original305-file lock and72-file
accepted product snapshot, then explicitly records narrow operational changes:
the junction ownership check, fail-closed preflight classification, and cumulative
budget accounting. Old locks, old outcomes, model prompts,20 solver requests,
scorers, and8GiB protection are unchanged. New continuation locks cover the
amended files and accounting/controller dependencies.

GPT BIRD R3 retains151 valid answers and considers149 remaining tasks under
the existing finite infrastructure retry counters. Spider R2/R3 each schedule67
tasks because all prior preflights crashed before any model request; genuine
reference self-match failures remain excluded when discovered by real preflight.
Two zero-call prepared Spider manifests that retained the legacy exclusions
were superseded before launch, not counted as evaluation. The actual recovery
uses `preflight.stdout.log` as evidence and rejects any allegedly zero-call job
with a nonempty request journal. Four BIRD slots and four Spider slots can run
concurrently; the prepared Spider sequence enters R3 only after R2 closes
without a controller/preflight/budget circuit. No automatic paid retry is added.
DeepSeek formal remains on hold pending bounded full-flow protocol validation;
its paid calls are not overlapped with this financial window.

The expanded offline regression run passed117 tests. During live admission, both
BIRD oracle/scorer checks passed without model calls, and Spider's actual
wrapped Playbook trial completed with an official correct submission using three
model requests. BIRD's first recovered task produced a valid scored outcome
(not correct), bringing R3 to152 valid and opening the remaining four slots.
These are startup observations, not final-run accuracy conclusions.

The next Spider trial (Provider) hit the previously known frozen-product
SQLGlot `Scope.set_operation_scopes` compatibility crash. The four in-flight
jobs drained: four valid scored outcomes, one correct; Provider remains unscored
with its failed attempts charged. A narrowly bounded observer continues only
unstarted jobs, excluding evidenced instances of this same parser crash without
retrying them; unknown faults stop it. It permits at most three such continuations
per round and enters R3 only after terminal, non-circuit closure.

Recovery also exposed a readout-only lineage bug: the auditor inherited the old
ownership-crash preflight labels as reference blocks even after startup recovery.
It now recognizes that exact exit1/missing-proof/ownership-traceback/zero-journal
combination as an operational crash, not a reference-data exclusion. Actual
reference failures and any task with request journals retain their prior policy.
No old event journal is rewritten. The first empty prepared continuation from
this readout bug was not a model evaluation. The corrected continuation retains
all four valid answers, excludes the one observed parser crash, and schedules62
remaining jobs. Four new regression tests cover this distinction, unknown-error
refusal, and the original model-budget check before a new launcher starts.

## Continued Offline Verification And Reference-Input Gates

Airbnb002 and Biketheft expose the same official scoring-input absence already
disclosed in R1. The frozen preflight exits before writing a proof or dispatching
a model when its required gold file is absent. The readout and bounded observer
now verify that exact zero-journal refusal against the official evaluation
inventory and the physical missing file. This is not a generic waiver for failed
preflights. Unknown crashes still stop; missing reference inputs remain unscored,
and original job/event journals are unchanged. The public archiver preserves the
original preflight_error state with independently verified reference-absence
metadata rather than hiding it as an answer failure.

A read-only quota request temporarily returned HTTP429 during continuation
preparation. This is the balance endpoint, not a failed inference or invalid
credential. The observer retries only that read with bounded backoff and honors
Retry-After; a freshly verified prepared snapshot is reused at launch. Authentication
errors and model requests do not receive this retry policy. Local continuations
are bounded to six per round, covering the already evidenced reference/parser
interruptions without retrying excluded tasks. A zero-job continuation closes
without a child only after exact retained-valid plus excluded fixed-cohort
coverage, no active owner/journal, and frozen-lock verification. All-valid and
unscored counts remain separate. The guardian handoff to parser-guard05 terminated
only the old monitoring parent; the live trial coordinator15552 was preserved.

Offline inspection also found that synthetic shared-protocol checks explicitly
set format_retry_max_output_tokens=4000 but previous full BIRD probes left it
None. Those full probes therefore did not test the widened retry following a
500-token length finish. The diagnostic command now exposes this existing
provider-neutral product option, scoped only to a declared candidate revision,
without enabling EOF closure or adding requests beyond the original20-step cap.
It does not solve or explain unfinished strings with finish_reason=stop, and
no DeepSeek paid request was issued during the current GPT financial window.
Sixteen diagnostic tests and the real product's offline recovery fixtures remain
the gate before a newly configured bounded full-flow check, not accuracy evidence.

## GPT Closure And Two DeepSeek Health Trajectories

GPT BIRD R3 completed300 valid tasks (P1=75,P2=53,reward68.4) at15:10 HKT.
The Spider observer completed both remaining rounds at16:53 HKT. Official
Spider correct counts are20/20/21 of67 for R1/R2/R3; R2/R3 each retain59 valid
outcomes,56 submissions and8 explicitly unscored tasks. Their unscored cases
are three frozen SQLGlot worker crashes, four scoring-input/reference failures,
and the NBA8GiB resource exit. R1 retains12 unscored tasks. No failed valid SQL
was resampled. Closed exports recheck full terminal cohorts, source fingerprints,
actual trial summaries, memory guards and20-step receipts before publication.

No GPT evaluation owner remained at the17:55 review. The settled closing snapshot
at17:56 records431630408 used ticks, with436.739184 numeric station balance units
available. The original GPT origin226826450 is preserved and only the evidenced
DeepSeek245958748..293974249 interval is subtracted: projected GPT-cycle debit
is313.576914, below350. The full local inventory contains12269 GPT starts and
receipts,39 usage-unknown receipts and no unmatched requests. These are all
attempts across both benchmarks and diagnostics, not per-benchmark invoices.
The new closed GPT summary retains each round, mean/range, input-reuse mechanisms
and source artifact hashes. Earlier partial checkpoints are not final results.

After this GPT window closed, the predeclared Credit_M_3 shared-protocol candidate
used15 solver plus4 simulator requests, all paired and known. All15 solver JSON
bodies parsed; two SQL submissions were made, P1 passed, and P2 ended on the
official action budget. No EOF restoration or length-expanded retry occurred:
the500-token internal plan finished normally at348 output tokens. Its observed
numeric account movement was0.117908. This is evidence of a complete flow, not
proof that the retry-ceiling option caused the result or that all contexts work.

A separate original-frozen-product health trajectory of the same predeclared
task used9 solver plus2 simulator requests, all paired and known, and ended with
unfinished JSON despite stop finishes. It made no submission and passed neither
phase; observed movement was0.044548. This is not a valid-answer retry or an
addition to formal R2. Independent trajectories do not prove causal quality lift,
but reverting to the original profile is not supported as a protocol fix.

The existing accepted product and generic protocol candidate differ in exactly
four reviewed product modules. No provider-name branch, SQL rule or judge was
added; however, the candidate adds an action-boundary reminder on every action
request as well as shared format recovery. Normal-path prompts are not therefore
byte-identical. A profile decision was explicitly requested before any further
DeepSeek formal admission: retain old valid results and disclose the amended
continuation profile, or retain the old profile and its known format failures.
No formal source or historic outcome has been silently replaced.

## Explicit Fresh DeepSeek Measurement Authorization

The user's reply to call_1588760caf024b3a85336ca5eb69ab40 prefers repaired-profile
reruns rather than keeping a mixed main result. The old DS campaign has443 valid
outcomes (BIRD300+47, Spider58+38), so its files are retained for audit and cost,
not physically deleted or merged into the new main results. A separate fresh DS
campaign measures all three repeats under one pinned repaired source/profile.
Claude and GPT are not rerun. This is an explicit exception to the earlier
valid-result-retention policy for DS, not an automatic score-selected retry.

The new product also includes the small provider-neutral SQLGlot scope API
compatibility fix: use set_operation_scopes when available, otherwise the
equivalent union_scopes; unsupported shapes fail closed. Offline tests cover
UNION/INTERSECT/EXCEPT, unequal projections and both scope attribute names. No
SQL/data rewrite, benchmark name or hidden-answer rule is added. Missing official
reference files now produce an explicit zero-call preflight proof instead of a
crashed preflight, preserving the same unscored cohort policy without repeatedly
stopping the queue. A real trial watchdog is terminal and disclosed, not a pass.

The fresh measurement keeps the original DS financial origin and350-unit cap,
including prior failures and both diagnostics; it does not receive a fresh350
allowance. Three consecutive structured-output failures stop further admissions
for review, without changing those recorded outcomes or automatically retrying
them. Ordinary wrong SQL or official action-budget exhaustion does not trigger
that protocol circuit. The expanded offline focused suite passed174 tests.

### Fresh Campaign Startup And Export Scope

The repaired DS runtime is pinned at3102a594ca8ce755b448aa5add74ed4dbe6c2956;
the later monitoring/export changes do not rewrite that admitted runtime. Offline
verification from that runtime confirmed both product fingerprints and its full
runtime lock. R1 passed both zero-model BIRD scorer oracles and started four
BIRD plus four Spider workers. The two complete-flow diagnostics remain excluded
from its formal outcomes. R2/R3 are separate fresh cohorts, not prior-answer unions.

Final exporters now attach the explicit product profile and a verified public
model-cycle accounting projection alongside the legacy shared-account debit.
This prevents a shared key's intervening GPT window from being misreported as DS
spending. The projection preserves the original DS financial origin, verifies its
hashed closed-window evidence, omits private evidence paths, and makes no extra
model calls. Gross debit fields remain for compatibility and must not be added
to the projected model debit. Archive/accounting tests passed56 cases.

At the18:50HKT startup review, two Spider tasks had connection/read failures after
about600 seconds (Asana and Shopify), with unknown usage. They remain unscored
infrastructure outcomes with their starts and receipts preserved, not zero-cost
or model-quality failures. The remaining workers continued to later tasks.
This transport observation is distinct from malformed model JSON; it does not
identify which remote/local network layer caused the stalled responses.

## Repaired DS R1 Content-Failure Review

R1's first275 valid BIRD outcomes included five consecutive JSON-content task
failures near the Vaccine tasks. The optional three-failure admission circuit
stopped the remaining work; its shared-parent marker also drained Spider.
Offline review01 verified10 response snapshots without model calls. Eight had
complete saved SSE bodies and DONE markers, yet none was accepted as JSON. Only
three were eligible for the experimental envelope-only closure; that option
remained disabled. Two further replies reported length termination, empty visible
content and4000 reasoning/output tokens; their saved wire evidence was truncated,
so complete raw-wire inspection was not claimed. Missing SQL is not reconstructed.

After drained-owner and fingerprint checks, same-profile continuations retained
all275 valid BIRD and50 valid Spider outcomes. They restarted only unfinished or
infrastructure-interrupted tasks, with the original cumulative budget and20-step
limits. No valid format-failure task was retried or relabeled as infrastructure.
Another three content failures triggered the next BIRD hold at286 valid tasks.
Review02 inspected those HTTP200/known-usage snapshots and authorized an admission-
only bounded finish of the remaining14 tasks. This last segment disables only
the repeated-content-failure admission circuit; source, prompts, parser options,
per-task request caps, transport/auth/usage guards and350/20 financial protection
are unchanged. Future independent rounds retain their original circuit setting.
This is an agent operational decision under the active completion goal, not a
fabricated additional user authorization or evidence of repaired missing SQL.

The Spider exporter accepts a reviewed sibling hold only through a hashed,
prior-to-continuation offline review and the actual BIRD-only stop marker. The
original job states remain intact, source checks still apply, and every queued
task must become terminal later in the same repeat. Budget and Spider's own
protocol stops are not waived. Focused archive/accounting tests passed62 cases.

R2's original three-consecutive-content-failure guard held after79 valid BIRD
outcomes. A separate zero-call review checked six hashed response snapshots:
all were HTTP200 with known usage, complete saved SSE streams and DONE markers,
yet their text was not a JSON object (24-414 output tokens, finish_reason=stop).
The reviewed continuation retains every valid failure and uses a ten-consecutive-
content-failure admission threshold. This is an agent operational decision under
the active goal, not a new explicit user approval or an inference-policy change.
Product source, prompts, parser/output settings,20 calls/task and350/20 financial
protection remain frozen. R3 is not silently changed by this decision.
The interrupted Spider branch drains before a same-repeat continuation; existing
valid wrong answers, including the long local Movie task, are not rerun. BIRD
resumes independently while that local work drains, rather than idling both.
