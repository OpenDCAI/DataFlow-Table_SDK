# Latest Our: auto-group GPT and DeepSeek continuation

## Scope and invariants

The user confirmed on November 6 that auto routing supports explicit model names;
manual group switching is no longer required. Claude's six closed units remain
unchanged on branch `dev/extraction-release-20261101` (result commit `b325d08`).
Continue Our only for GPT-5.6-terra and DeepSeek-v4-flash, each on BIRD-Interact300
and Spider2-DBT67 for three independent repeats. CLI baselines remain historical.
The measured product remains `e1448945df3e7cf77dc806ee43e7e16a5432475e`.
Source snapshots are checked against the accepted R1; no prompt, product repair
policy, output-token limit or scorer change is included in this scheduling update.

- BIRD and Spider run concurrently, four workers each. A real BIRD startup task
  must become valid before the other three BIRD workers are admitted.
- Different BIRD repeats/models do not overlap because official task database
  names lack a repeat namespace. Different API ports alone do not fix that.
- Every solver attempt has the same 20-model-request cap. Simulator usage is
  separately recorded. Spider trials retain the approved 8 GiB process-tree cap.
- Every valid correct and wrong result is retained. A continuation keeps the
  original budget origin and task-attempt counters, never best-of scores.
- The updated user goal permits USD350 cumulative observed debit per model's
  three-repeat/two-benchmark campaign and requires a USD20 balance reserve.
  Existing admitted manifests are not rewritten; new repeats and the GPT BIRD
  continuation use the new ceiling. The original active Spider segment's lower
  USD300 ceiling remains conservative until that segment closes.

## Controllers and operational evidence

`experiments/run_auto_model_repeats.py` supports an explicit model order (normally
GPT R1/R2/R3, then DeepSeek R1/R2/R3). For each independent repeat, it starts only after prior controllers and
trial owners are gone, both fixed cohorts have been scanned, and closed logs pass
duplicate/malformed/unreceipted-start checks. Unscored reference/resource/runtime
items remain explicit; a full scan does not falsely certify every item as scored.

State is stored in `runs/latest_our_auto_20261106/progress.json`; follow
`bird_result_dir` and `spider_result_dir`, not the original R1 directory. Each
`unit-<model>-r<repeat>.json` preserves the separate same-repeat branch lineages.
Restarting the supervisor with `--resume` validates the exact schedule and frozen
chains, refuses a live competing supervisor, and adopts live workers without
relaunching their paid work. Windows PID reuse is checked against actual process
arguments. A live preflight launcher is recognized before coordinator_pid.json
exists. Unit tests cover those startup/PID cases.

BIRD transport recovery is limited to three continuation segments per repeat,
requires new valid progress, closed receipts and observed HTTP502/503/504 or
supported connection errors, and waits 90 seconds before rechecking. It never
automatically retries authentication, budget, unknown-success usage or unclassified
errors. Original finite per-task attempt counters remain enforced.

On the actual GPT R1 initial pass, 19 valid BIRD results preceded four observed
HTTP502 nginx responses and two local stop-before-upstream cancellations. The
first continuation retained all19 and reached29 valid results before another
transport circuit; the supervisor prepared the next continuation retaining29.
These are partial observations, not final success rates or a claim about the
gateway's internal cause. Balance was positive; no invalid-token diagnosis was made.

Spider reproduced the already disclosed frozen-product SQLGlot Scope attribute
error on Provider and Quickbooks002. The exact traceback, not task name alone,
allows an unscored runtime exclusion. Remaining unstarted tasks continue after
the old Spider controller/trials drain; sibling BIRD need not stop. No paid retry
of those runtime failures and no mid-evaluation product patch is performed.
Unknown errors still require review rather than an unlimited restart loop.

## Cost accounting and monitoring

GPT's original account origin is total_used226826450, total_available173173550
(USD346.34710). Top-ups do not reset spending. Its first exclusive paid window
ended at19:40:44.871201 HKT with total_used245958748, so that window's observed
debit is USD38.264596. All GPT paid owners had drained before DeepSeek's opening
snapshot used that exact cumulative counter. DeepSeek's exclusive ongoing window
is `(current.total_used - 245958748) / 500000` while no GPT work is admitted.
Do not apply GPT's original raw delta after this handoff and label the intervening
DeepSeek spend as GPT. Resuming GPT will require an explicit, evidenced accounting
carry-forward that retains its USD38.264596 prior debit and USD350 model ceiling.
No such continuation is admitted merely because a balance remains positive.
Receipts with unknown usage or a failed HTTP request are not treated as free.
Concurrent BIRD and Spider account movement is not a per-benchmark invoice.

Read-only worker monitor (automatically follows future repeats and models):

```powershell
powershell -NoProfile -File experiments/watch_claude_our_formal.ps1 `
  -ResultDir runs/latest_our_gpt_repeats_20261106/replicate-01 `
  -AutoSequenceDir runs/latest_our_auto_20261106
```

Despite the historical filename, its heading uses the actual manifest model,
separate BIRD/Spider continuation roots and the newest shared quota snapshot.
Closing this monitor does not stop paid evaluation workers.

Final BIRD publication also identifies live evaluation owners by their actual
command and workspace, rather than rejecting an unrelated process that reused
an old Windows PID. This does not waive terminal-controller or full-cohort gates.
Every closed attempt must have a paired receipt, without duplicate, malformed or
orphan entries. Failed requests with unknown token usage remain disclosed and
included in observed account movement; a paired error receipt does not imply a
free request. The archive checks are offline and make no new model calls.

## Scheduling around a model-specific outage

At19:25 HKT, a DeepSeek-only supervisor was launched with `--models deepseek-v4-flash`
and `--after-sequence runs/latest_our_auto_20261106`. It only waits until the GPT
supervisor and actual latest BIRD/Spider owners have drained; it does not treat
unfinished GPT work as completed and does not launch another BIRD against a live
task database. This keeps the second authorized model from being permanently
blocked behind GPT's transport outage. Model calls do not begin during this wait.

Before a fresh repeat's zero-model scorer check, the controller verifies that all
eight DB/simulator ports are free. If a closed campaign still owns the default
listeners, it records a fresh free block in the unstarted manifest and runtime
configuration. It neither stops old services nor alters inference. An actual
read-only check found old Claude R3 services on16000-16301 and a free candidate
DeepSeek block on38000-38301; allocation occurs only when DeepSeek is admitted.

The monitor follows `handoff.json` to the DeepSeek sequence only after a real
manifest exists there. GPT's remaining units stay explicitly deferred until
transport recovers. Account movement spanning another model's later work must
not be mislabeled as isolated GPT cost when GPT eventually resumes; original
spending is retained, and all model-tagged attempt ledgers remain available.

## AC-only idle protection

The existing `scripts/keep_extraction_eval_awake.ps1` is attached to the actual
DeepSeek supervisor PID and UTC creation ticks, not just a reusable PID. On AC
power it holds only that helper thread's system-idle sleep request; on battery
or controller exit it releases the request. It does not change a global power
plan, keep the display on, override lid close/manual sleep/shutdown, or bypass
an administrator-only powercfg query. The live status is recorded under the
sequence's `awake.json`; the actual AC holding state was verified on November6.

## Operator Hold and Isolated Validation (November7)

The user explicitly chose to hold further BIRD dispatch after the R1 repair-plan
truncation finding. R2 BIRD drained with 47 valid outcomes (P1=11, P2=10) and four
local stop-interrupted tasks. All 643 BIRD starts have receipts, with no unknown
usage or HTTP errors. These are incomplete R2 results, not a completed repeat.
Spider continues under its existing frozen configuration. The sequence's
`bird-operator-hold.json` records the decision; no formal BIRD configuration is
changed and its valid correct/wrong results remain untouched.

The separate protocol probe uses `run_bird_protocol_probe.py` and a reviewed
isolated source patch staged by `stage_bird_protocol_candidate.py`. It cannot
overwrite an admitted formal source. Its first selected-task pair keeps both
500-token internal-plan and 4000-token action caps unchanged. A separately
identified candidate-only diagnostic permits a 4000-token internal plan; both
remain at most20 solver calls per arm, with every simulator/solver attempt logged.
Selected-case diagnostics are not formal accuracy estimates. Automatic paid
retries are disabled; a shared observed USD3 diagnostic stop and the original
USD350 model-cycle/USD20 balance guards apply. Overlapping Spider work means
that diagnostic-window account movement is not a diagnostic-only invoice.

`eval_model_windows.py` is an offline projection with tested immutable origins,
closed/disjoint foreign-model windows, exact integer account units, top-up
independence, the USD350 net model cap and unchanged USD20 physical reserve.
It is not connected to a live guard and does not authorize an exclusion. GPT
cannot use a synthetic or still-open DeepSeek window as a new budget origin.
