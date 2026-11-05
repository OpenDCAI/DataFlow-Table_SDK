# Latest Extraction handoff and repeat campaign

## Frozen product
- Branch: dev/extraction-release-20261101.
- Measured product commit: e1448945df3e7cf77dc806ee43e7e16a5432475e.
- Current 71 product Python files match the measured R1 snapshot.
- Profile example: examples/extraction_stable_profile.py.
- Product uses the measured legacy repair policy with evidence_v2 runtime, not the experimental adaptive_evidence policy.
- This handoff changes evaluation scheduling/accounting, not product inference.

## Claude R1
Compact summary: packages/tableflow-bench/extraction/evaluation_artifacts/latest_our_claude_r1_20261101/summary.json.
- BIRD: 300 valid, P1 87/300, P2 57/300, mean reward 0.260, mean latency 85.98 s.
- Spider: 61 valid, 56 submissions, 18 correct over fixed 67 tasks (26.9%).
- Spider successes: 11 modeled SQL, 5 supplied-database reuse, 2 supplied-relation completion.
- Six unscored tasks remain in the denominator. This is stage-level, not full-system evaluation.

## November 5 confirmed scope
Only repeat latest Our: 2 benchmarks x 3 models x 3 independent repeats.
Claude Code/Codex retain historical baselines; do not describe them as simultaneous reruns.
Retain existing Claude R1, including wrong outcomes. First run Claude R2/R3.
GPT/DeepSeek wait for gateway-group switches; no automatic cross-group calls.

## Claude R2/R3
- Campaign: runs/latest_our_claude_repeats_20261105.
- Entry: experiments/run_latest_our_claude_repeats.py.
- Tests: packages/tableflow-bench/extraction/tests/test_latest_our_repeats.py.
- Each repeat has fresh outputs, with no answers copied from another repeat.
- BIRD 4 isolated service/database slots and Spider 4 isolated project slots run concurrently.
- Keep 20 actual agent requests/task, no grace; 1800 s infra watchdog, not 300 s solving cutoff.
- BIRD simulator calls are additional and recorded separately.
- Offline scorer/reference gates precede task dispatch; failed attempts and unknown usage remain in journals.
- R3 begins only after R2 sweeps the full manifest with no circuit stop.
- A swept Spider manifest can contain disclosed reference-data blocks; it is not necessarily 67 valid scores.
- Partial/stopped rounds require audited recovery, never blind relaunch or answer selection by score.
- Budget sharing does not join or aggregate outcomes from separate repeats.

## Budget
Read-only November 5 balance: USD54.33464. Keep USD20 reserve and USD100 observed shared-debit stop.
This does not guarantee enough credit to finish both remaining Claude rounds.
Stop new admissions on reserve/quota/auth failures; in-flight charges may settle later.
Observed account movement is not an invoice and may include other account activity.

## Writing
Latest Claude R1 exceeds historical Claude Code/Codex three-run means on both benchmarks.
BIRD quality is still within previous Our ranges, not above the previous best run.
The new result is one run, not a controlled mechanism ablation or full three-model result.

## Finite BIRD recovery while Spider is live

BIRD R2 stopped after six tasks received explicit upstream-error frames inside HTTP200 streams.
All 68 valid outcomes are retained, including wrong answers. The separate recovery segment is
replicate-02-bird-recovery01 under the same campaign; it is not another replicate.
The original BIRD process was verified dead, while Spider remained live and was not restarted.
The recovery uses fresh service ports, the same product/scorer/prompt/budgets and original
account opening balance. One failed task first receives its second and final attempt;
a valid outcome allows expansion, while failure closes the startup gate.
Prior infrastructure attempt numbers are preserved so creating a directory cannot reset retries.
The registry recovery_segments.json links both BIRD segments and the original Spider run.
Thirty focused tests passed, including live-process exclusion and across-segment retry limits.

## R2 recovery join and R3 admission

The initial R2 controller cannot observe a separate BIRD recovery segment.
experiments/finish_recovered_claude_repeats.py reads recovery_segments.json and
waits for both authoritative controller PIDs to exit before auditing the joined R2.
It does not stop or restart the active workers. A complete BIRD valid cohort,
complete Spider sweep with disclosed reference blocks, and clean accounting are
required. Outstanding Spider infrastructure failures require finite recovery first.
Once ready, a single atomic R3 admission lock prevents duplicate launches.
R3 uses fresh service ports 9600--9900 and retains no R2 answers. The original
product profile, prompts, step cap and campaign budget remain unchanged.
Insufficient credit stops admission rather than starting a doomed round.
Monitor state: rollover_progress.json. Forty-three focused tests passed.
