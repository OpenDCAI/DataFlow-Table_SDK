# Approved Claude budget extension and BIRD continuation

On November6 the user explicitly approved increasing the current Claude campaign's
cumulative dispatch ceiling from100USD to200USD, retaining the20USD reserve.
This is not an additional200USD allocation and not an approval to switch model groups.
The original opening quota counter remains total_used122832680. Previously spent
100.318226USD is still included; a credit grant or new continuation does not reset it.
Historical run manifests retain their original100USD settings.

The local authorization record is
`runs/latest_our_claude_repeats_20261105/budget_amendment_200_20261106.json`.
The BIRD preparation validates explicit confirmation, model, campaign scope, reserve,
absolute ceiling and unchanged opening counters before admitting more paid work.
Its hash is retained in each new continuation manifest.

R2 resumed at
`runs/latest_our_claude_repeats_20261105/replicate-02-bird-recovery03`.
It retains all176 valid correct and incorrect outcomes and schedules124 remaining
tasks. The four local budget cancellations retain their prior attempt numbers.
The original product, task set, prompts, scorer and20-request solver policy remain
unchanged. Zero-model Query/Management oracle checks passed before admission.
The startup gate recorded a new valid outcome and admitted all four workers.

`experiments/finish_claude_bird_repeats.py` supervises the R2-to-R3 transition.
It waits for actual R2 controller/task PIDs to exit, successful controller closure,
a completed300-task sweep and no active slots. Finite exhausted infrastructure
outcomes remain disclosed rather than silently retried forever. Budget stops,
partial sweeps and controller errors cannot trigger a new paid repeat.

R3 is prepared from its own already-closed Spider lineage and original R3 BIRD
source, never the R2 answer lineage. It must have zero retained BIRD answers and
300 pending tasks. A zero-model scorer preflight precedes paid execution. Both
R2 and R3 share the approved200USD ceiling and20USD reserve. The guard stops for
review instead of increasing the budget, changing groups or silently restarting
an unexpectedly interrupted queue.

The status file is `runs/latest_our_claude_repeats_20261105/bird-r3-admission.json`.
The intended fresh R3 output is `replicate-03-bird-recovery01` in that campaign.
The local guard is single-admission and does not proceed to a fourth repeat.
Like the original policy, the local ceiling stops new dispatch; already-in-flight
settlement can slightly exceed the threshold and must remain included in costs.

## November6 transport stop and finite recovery

At11:56 the first200USD continuation stopped after three consecutive upstream
600-second read timeouts. The circuit then cancelled the remaining in-flight
work locally; one interrupted task had already earned a phase-one pass.
The raw controller therefore showed36 P1 passes, but the canonical184 valid
outcomes contain35 P1 passes and27 P2 passes. The interrupted partial score is
not reported as a valid result. All121 segment starts have receipts, with3
unknown-usage HTTP-error receipts; those unknowns are not free calls.

At11:59 `replicate-02-bird-recovery04` was launched, retaining all184 valid
results and116 pending tasks. Prior infrastructure attempt numbers remain
preserved; the cumulative200USD cap and20USD reserve are unchanged. Preparation
observed101.73836USD cumulative debit and452.59628USD available. The fresh
continuation requires a real single-task startup gate before four-worker
admission, plus the same zero-model scorer preflight. This is one finite
transport recovery, not an unrestricted automatic restart loop.

The prior R3 guard exited without admitting R3 because the R2 sweep was
incomplete. After verifying its PID had exited, its lock was preserved as
`bird-r3-after-r2-200.guard.closed-20261106-115724.lock`. The replacement guard
follows recovery04 and retains the same independent R3 admission requirements.

`experiments/archive_our_bird_repeat.py` is an offline final-result exporter.
It requires a closed successful300-task sweep with no live owners or slots,
validates frozen inputs and same-model/same-repeat journals, and reconciles
canonical outcomes before publication. Unscored infrastructure tasks are
disclosed and contribute no passes or reward to the fixed300-task denominator;
partial phase passes earned before an infrastructure interruption are reconciled
separately. Token and latency totals for valid outcomes remain distinct from
all-attempt accounting. The exporter makes no model or quota-network calls.

## Parallelism and the203-task checkpoint

At12:16 the canonical R2 cohort contains203 valid tasks,42 P1 passes,31 P2
passes and38.7 reward;97 tasks remain. This is a partial cohort, not the final
300-task accuracy. The new continuation has advanced beyond its single-task
startup gate and is running four simultaneous solver processes. Its first226
response receipts at12:15 contain no HTTP errors or unknown usage. Cumulative
campaign debit at the12:16 quota checkpoint is106.558478USD, not a BIRD invoice.

The official runner initializes with the unchanged task.instance_id, while
`external/BIRD-Interact/BIRD-Interact-ADK/shared/db_utils.py:create_task_db`
names the mutable clone as base_db + '__' + sanitized task_id. It does not
include a replicate or service-port namespace. Separate API ports therefore
do not isolate two simultaneous repeats of the same task on this PostgreSQL
cluster: initialization/reset/cleanup could affect the other repeat. This is
why the current R2-to-R3 guard serializes repeats, not individual tasks.
Four is the configured worker count, not a measured hardware maximum.
More workers within one unique-task queue do not have that same-task naming
collision, but require a separate resource/load assessment. These checks were
read-only, with no extra paid probes or changes to live solver settings.

## Later502 burst and recovery05

Recovery04 retained208 valid tasks before another circuit stop at12:19.
Its canonical results are43 P1 passes,31 P2 passes and39.4 reward;92 tasks
remain. Three solver responses for news_3/news_5/news_6 returned an nginx
HTTP502 page in10.23/3.60/7.44 seconds around12:19:30-12:19:40. A simulator
response for news_4 had received HTTP200 but its body stream ended with
ChunkedEncodingError. This is distinct from the earlier600-second read timeout.
It identifies the failed HTTP boundary, not which gateway/upstream component
caused it. There was no401/402/403 in this error burst. Local circuit
cancellations of news_7/news_8 are not additional upstream errors.

All309 new-segment starts have309 receipts, with4 unknown-usage responses;
those failures remain billed/unknown in the audit, not silently dropped.
At12:22 recovery05 was prepared with208 valid outcomes retained,92 pending,
all prior infrastructure attempt numbers preserved,107.369628USD cumulative
debit and446.965012USD available. It again uses the same single-task startup
gate before four-worker admission, unchanged product and20-step solver cap.
The replacement R3 guard follows recovery05 only after the old guard PID was
verified absent and its closed lock archived. The shared200USD cap and20USD
reserve are unchanged; this is finite per-task transport recovery, not a
reset of attempt counters or an unrestricted paid retry loop.

The first recovery05 rollover observer started before the R2 preflight had
published coordinator_pid.json and exited with FileNotFoundError. It issued
no model calls and did not restart or interrupt the evaluation. After the
actual R2 owner PID was published and verified live, only that observer was
relaunched and its previous lock preserved. Admission state then confirmed
waiting_for_r2_processes for recovery05. Future manual observers must be
started after the evaluation owner metadata exists, not alongside preflight.

## R2 closed and independent R3 admitted

At13:34 recovery05 closed successfully with300/300 valid outcomes and no
unscored infrastructure tasks. The complete R2 result is73/300 P1 (24.3%),
51/300 P2 (17.0%), reward sum66.4 and average reward0.221333. Mean/P50/P90
valid task latency is156.920980/141.408097/262.075641 seconds. The300 valid
records contain84,924,902 input,998,667 output and53,004,939 cached-input tokens
(cached input is a subset, not extra input). Nine valid records are classified
agent_failure; ordinary scored wrong answers need not carry that error class.
Every valid correct and incorrect outcome was preserved across resumptions.

The terminal recovery05 segment has1,175 starts and1,175 receipts, with zero
HTTP errors, unknown usage or unclosed starts. The linked R2 accounting also
includes its Spider work and earlier failed attempts:4,870 starts,4,868
receipts,10 unknown-usage responses and2 old unreceipted starts, with no
duplicates or malformed lines. These unknowns remain disclosed, not free.
The shared campaign debit snapshot at13:33:16 is128.714986USD; this includes
other benchmark/repeat work and is not a BIRD R2-only invoice.

After the actual R2 owners exited, the existing guard prepared an independent
R3 at `replicate-03-bird-recovery01`, verified zero retained BIRD answers and
300 pending tasks, and passed both zero-model official scorer checks. R3 is
now executing a real initial validation task with the same20-request solver
limit, four service slots, frozen product and unchanged shared200USD cap.
The R2 final artifact is `claude_bird_r2_closed_20261106.json` in the public
`latest_our_campaign_20261105` artifact directory. Its exporter was exercised
against the real closed cohort, not just unit-test fixtures, with zero model
calls and no quota-network calls. R3 and the other two model groups remain
incomplete; this closure is not a completion claim for the full campaign.

## Finite R3 transport observer

The first independent R3 segment stopped at13:46 after four upstream502
receipts. It retained7 valid outcomes (P1 one, P2 zero); all133 started calls
have receipts, with4 unknown-usage failures preserved. This is not a valid
full-round accuracy estimate. At13:55 `replicate-03-bird-recovery02` resumed
with those7 valid outcomes retained and all6 pending infrastructure attempt
numbers preserved. Preparation observed130.937648USD shared debit and
423.396992USD available. Its startup gate produced another valid outcome
and admitted four workers around14:00. Frozen code, prompts and20 steps
were not changed and the shared200USD cap was not reset.

`experiments/guard_bird_transport_recovery.py` now observes that live owner.
It admits a fresh same-repeat continuation only after all old owners are
actually gone, the controller closed successfully, the stop reason is the
three-consecutive-infrastructure circuit, the segment made new valid progress,
and receipts prove recognized502/503/504 or network-read/stream failures.
It cools down90 seconds and rechecks before using the existing preparation,
scorer preflight, startup gate, finite per-task attempts and quota checks.
No extra model probe is added. Auth/quota failures, budget markers, unknown
successful usage, unexpected local/provider errors, unclosed ledgers and
failed startup gates stop for review instead of being bypassed.

There are at most3 recovery segments for this R3, including the manual
recovery02 already used. The observer can therefore admit only2 more segments.
Its exclusive lock prevents duplicate admission. State is recorded in
`bird-r3-transport-guard.json`; follow its `current_root` after any automatic
continuation rather than assuming recovery02 is always the active directory.
It never starts another repeat or switches model groups. The combined guard,
budget, archive and continuation test selection passed163 offline tests.

The complete R1/R2 quality comparison against historical Our is29.0/19.0%
and24.3/17.0% P1/P2 for the new version, versus28.7/19.3% and33.3/21.0% for
historical Our. Equal two-round weighting gives26.7/18.0% versus31.0/20.2%.
Thus the current data show a BIRD decline against historical Our, despite
remaining above historical CLI baselines. Do not use the old low-scoring R3
to claim a new-version improvement from an unequal two-versus-three-round
comparison, or attribute the decline solely to the gateway without evidence.

## Offline R2 regression diagnosis

`experiments/analyze_bird_regression.py` compares the same300 tasks using the
historical Our R2 Git blob39aff2b7d6642b085575a908479df8251799b868 and the
closed new R2 canonical outcomes, without any model calls. P1 has49 tasks
passed by both versions,51 old-only passes and24 new-only passes, reconciling
100 old passes to73 new passes. P2 has32 both-pass tasks,31 old-only and19
new-only, reconciling63 to51. No new-side lost task exhausted20 model calls.
Of the51 P1 losses,50 submitted SQL but did not pass; only1 has an explicit
agent error. Of the31 P2 losses,28 already failed P1, so most are not isolated
follow-up-phase regressions. These are observed terminal states, not a proof
of the semantic cause of any rejected SQL.

All300 historical records report direct_debug_repair, grounded_query_spec
and join_evidence_repair enabled. Frozen-source AST inspection shows the new
caller leaves direct_debug_on_generic_rejection, query_spec_planning,
enforce_phase_delta_contract and include_join_evidence_in_repair disabled.
The actual BIRD source hash matches the corresponding measured product file
(7fb6fd2ebecaa30a57ae02ee5cb2296c0845dbc2f0a80e4d0149a4c514e4b007).
This establishes a caller-policy difference, not that enabling those policies
would recover all lost tasks; the historical and new model draws are not
contemporaneous. The user has been asked whether to drain the frozen R3 first
or stop new dispatch and test policy differences in a separately labeled arm.
Until a reply, no formal policy or valid result is changed. The diagnostic
artifact is `claude_bird_old_new_r2_diagnostic_20261106.json`; it includes
task-level scalar witnesses but no SQL, questions, GT or prompts.

## Automatic recovery witnessed after87 valid tasks

At14:54 recovery02 stopped with87 valid outcomes (P1 sixteen, P2 ten,
reward14.2) and6 pending infrastructure attempts. All1,066 segment starts
have receipts, including3 unknown-usage HTTP failures. A direct503 response
reported system_cpu_overloaded with current94.3% and threshold90%; that is
the server's returned claim, not a measurement of local worker CPU. Local
HTTP500 wrappers and two cancellations followed the circuit stop. This
explains the transport interruption, not the already-scored wrong answers.

The guard verified owner exit, entered its90-second cooldown, rechecked
the evidence, and at14:56 prepared `replicate-03-bird-auto-recovery02` without
manual restart. It retained all87 valid outcomes and prior per-task attempt
numbers, with213 tasks pending and the same cumulative200USD/reserve20USD
policy. Preparation observed147.621962USD shared debit and406.712678USD
available. Two of the maximum3 R3 recovery segments are now used. No answer
from another replicate is retained. Follow the guard status for the current
root; the public87-task artifact remains explicitly partial.

A separate same-task prefix check on86 valid R3 outcomes found new R1/R2/R3
P1 counts18/20/15 and P2 counts12/14/9. These are equal86-task cohorts, not
comparisons of partial R3 rates to full-round R1/R2 rates. Both the actual
agent source and agent_job caller hashes are identical across the three new
rounds. R3 has not silently changed policy; the previously identified policy
difference is between the historical configuration and all new rounds.

At15:48 the same automatic continuation reached218 valid R3 tasks, with
P1 forty-four, P2 thirty-two, reward40.4 and82 tasks pending. This remains
a partial cohort. The continuation was observed with four actual worker
processes and no HTTP errors in its first1,625 receipts at15:46; valid
outcomes were not retried. The linked audit at the checkpoint has3,634
starts and3,630 receipts, with4 requests currently in flight and no malformed
or duplicate evidence. Shared cumulative debit is177.990256USD, leaving
22.009744USD before the approved local dispatch ceiling; account balance
is not the limiting authorization. The cap will not be silently expanded.
The policy-choice question remains unanswered, so the original frozen
configuration is still running and no extra paid policy probe was launched.

## Approved300USD cumulative budget

The user subsequently authorized a300USD ceiling for this continuation and
as the default for future independent model campaigns, replying to question
`call_f3f2552f0b714c76ab1c60d559de51f2/0`. The original billing origin
total_used122832680 and20USD balance reserve are preserved. Local approval
is recorded in `budget_amendment_300_20261106.json`; earlier100/200USD run
manifests and approval files remain unchanged.

The already-running processes had loaded their200USD cap at startup and
closed under that old cap at16:14, retaining282 valid R3 outcomes. Three
records explicitly report pre-dispatch budget cancellation; one reports a
local HTTP500 during the stop. The segment has2,498 starts and2,498 known-usage
receipts with zero upstream HTTP errors. Its raw P1 count includes one partial pass in an interrupted task;
the canonical282 valid outcomes have67 P1 passes,44 P2 passes and60.1 reward.
No partial infrastructure score was promoted into a valid outcome.

At16:29 `replicate-03-bird-budget-recovery01` resumed only the18 pending
tasks under the actual300USD configuration, with282 valid outcomes retained.
Preparation observed200.778484USD cumulative debit and353.556156USD
available. All four prior budget-cancelled attempt numbers were preserved.
This explicitly authorized budget continuation does not reset the transport
recovery count: the replacement observer retains2 of3 used, after verifying
the old observer exited and preserving its lock/status. The real startup
task completed and four-worker admission resumed, reaching284 valid tasks
by16:33 without new HTTP errors. Product and interactive policies are unchanged.

Future explicit-model preparations now default to300USD per complete model
campaign (three repeats across both benchmarks), not per individual run.
Existing explicit limits are not silently changed. Offline tests verify
the300USD cap, original quota origin, reserve and preservation of older
campaign authorizations. This budget reply did not authorize a policy change
or additional paid ablation; those remain a separate unanswered choice.
