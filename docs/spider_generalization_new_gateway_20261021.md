# Spider Module Comparison On The New Gateway

## Objective And Cohort

Compare the frozen 46/60 control against the frozen 52/60 public ExtractionEntry
on the original Spider2-DBT projects. Use the original 68-task manifest and its
67 source-available projects. Four projects have known unavailable/incompatible
gold resources and must remain resource failures, not model errors. Each paid
task/profile first needs a fresh successful public-entry/DBT/scorer preflight.

This is not the historical project-only OurDbtGenerator evaluation. Every SQL
edit must go through the selected frozen public ExtractionEntry implementation.
The comparison is of both complete versions, not a causal feature ablation.

## Common Formal Protocol

- Gateway: the newly authorized account at `http://39.96.222.203:3000/v1`.
- Model: `claude-sonnet-5` for both versions; reported aliases are recorded.
- Version roots: `baseline46_src` and `relational_grain_src` under
  `runs/extraction_goal52_20261019`.
- Twenty actual upstream model requests per task, shared by project actions,
  native generation and repair; zero additional grace or paid automatic retry.
- Common native SQL generation allowance: 8,192 output tokens. The transport
  boundary adapts the older frozen API without editing either product snapshot.
- Both project-action and native-generation request timeouts: 180 seconds.
  There is no 300-second quality cutoff. The 1,800-second process watchdog is
  infrastructure protection, with failures recorded separately.
- Official DuckDB matcher unchanged; scorer-only connections use one thread
  and a 600-second CPU protection limit.
- At most four isolated jobs; the Asana pair must first demonstrate real
  module use, no infrastructure/scorer failure and at least one submission.
  A correct answer is not required to pass this operational gate.
- Public source rows and documented DBT dependencies are supplied identically.
  Gold/reference material is available only to offline preflight/scoring.

The local gateway and loopback endpoints bypass the desktop proxy. This removes
an unnecessary transport hop, not evidence that the proxy caused a prior fault.
Credentials are encrypted for the current Windows user and excluded from Git.
The endpoint currently uses HTTP, not TLS.

## Budget And Evidence

Formal run: `runs/spider_generalization_20261021_teacher/paired_formal_direct180_r1`.
Its controller declares the complete cohort before dispatch, alternates profile
order, writes atomic progress, and retains every HTTP attempt/start/response.
Quota is checked before paid dispatch and every 15 minutes. At 25,000,000 remaining
gateway units, or if a quota check fails, no new jobs are launched; active jobs
finish. That reserve is approximately USD 50 at the observed initial mapping of
150,000,000 units to the user-supplied USD 300 account allocation. It is not a
token-pricing estimate, and active jobs can consume part of the reserve. Balance
endpoint HTTP 429 honors Retry-After: new paid jobs wait while offline preflights
may proceed. It does not mean model quota is exhausted. HTTP 401/402/403 or three
other consecutive balance-check failures stop dispatch. Quota checks are journaled.

The first new-account diagnostic is retained separately under
`paired_documented_gate`: control submitted and scored zero; enhanced reached
the real module twice but its project-action request hit the former 90-second
read timeout through the desktop proxy. All 34 requests are journaled, including
one with unknown usage. That interrupted pair is not pooled into formal quality
results. Unknown usage is not zero cost. This common transport revision is
applied before the new formal pair and is not based on selecting correct answers.

The first formal Asana pair submitted once per version, with both official
scores zero, 20 model requests each and no infrastructure/provenance failures.
Expansion stopped only because the balance-read endpoint returned HTTP 429.
Those two completed results are retained; the other 66 tasks continue under
`paired_formal_direct180_r1_remaining` with the identical model/source protocol.
The combined reporter rejects replacement of a completed task/profile and
checks that every continuation preserves the evaluated model and configuration.
These are disjoint completed trajectories, not a best-of-attempts union.

The focused adapter/context/queue/offline-recovery checks pass 57 tests. This is compatibility
evidence, not benchmark accuracy. Formal completion and any generalization
conclusion require actual paired results; ready preflights are never counted as
correct answers. New observations do not change either frozen product version.

## System Suspension Handling

Windows power events show lid-close standby at 16:36 and lid-open recovery at
20:57 on October 21. Four in-flight jobs crossed the wall-clock infrastructure
watchdog while suspended. These are not evidence of slow model inference.
The completed Xero control record and candidate survived and were officially
scored offline, with no new model calls or changes to the record/database.
Other interrupted jobs lacking candidates remain infrastructure work, not
incorrect answers or silently discarded attempts.

The optional `scripts/keep_extraction_eval_awake.ps1` helper holds idle sleep
only while the identified controller process lives and AC power is connected.
It releases the hold on battery or controller exit, leaves the screen free to
turn off, and does not change the power plan or block explicit lid-close sleep.

## Bounded Infrastructure Recovery

The completion coordinator waits on the original controller PID and creation
time, keeping the combined report current without model calls. After a terminal
first sweep only, it selects unsubmitted transient transport/5xx failures and
verified system-interrupted jobs without preserved candidates for one additional
common-protocol attempt. Unknown watchdog causes and non-transient protocol
errors require inspection instead of a blind paid retry.
Existing valid scores and agent failures are never selected, irrespective of
their correctness. Preserved records/candidates are flagged for offline scoring
rather than paid regeneration. Quota/permission circuit stops require attention,
not an automatic restart. Selected profiles are explicit, so the other version
of the same task is not needlessly rerun.

The combined reporter requires an explicit infrastructure-recovery option and
rejects replacement of valid scored records. Original failed-request costs and
unknown usage remain in all-attempt accounting. Source/harness hashes are checked
before a recovery pass; it has fresh offline gates and no retry-until-correct loop.

A preflight-only failure may join the bounded recovery pass only after a
separate zero-model-call recheck passes. Its task/profile, product and harness
hashes, public input hashes, generation policy and scorer settings must match
the original preflight configuration. The recheck proof is fingerprinted before
selection, and the paid controller still runs its normal preflight gate.
This does not permit rerunning a valid incorrect or agent-failure result.

Divvy enhanced initially hit the 600-second gold self-match protection before
any model request. A later same-protocol offline recheck passed the official
gold self-match and real module entry validation. Only this never-started
profile is registered for bounded recovery. Divvy control had a preserved
completed record/candidate when a second lid-close interval (23:14-23:42) crossed
its scoring phase. The original candidate was scored offline as incorrect and
its missing summary reconstructed without model calls. The restoration helper
rejects existing summaries, scorer errors, mismatched sources and incomplete
attempt accounting; it does not modify generated SQL or candidate databases.

## ATP Tour Watchdog Observation

Both `atp_tour001` profiles reached the shared 1800-second infrastructure
watchdog on October 21, independently of the earlier lid-close interruption.
Neither has a finished record or submitted DuckDB candidate. Control completed
17 HTTP requests, all successful, totaling about 463 seconds; enhanced completed
13 successful requests totaling about 351 seconds, with one additional unfinished
attempt retained in the ledger. The remainder is not measured gateway latency:
it includes local preparation, module execution, tool work and process overhead.
Both module logs expose 61 source tables. This is evidence of a costly case,
not a function-level CPU profile or proof of one specific root cause.

The enhanced attempt preserved one generated SQL artifact, but that artifact
alone is not a completed, officially scored task. Neither attempt is silently
counted as a wrong answer or selected for a blind paid recovery. These two
watchdogs require explicit inspection and remain outside valid-pair comparisons
until there is a defensible outcome. Original sources, prompts, limits and
official matching rules remain unchanged for the continuing queue.
