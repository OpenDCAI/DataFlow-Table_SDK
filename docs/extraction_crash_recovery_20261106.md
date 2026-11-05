# November 6 offline crash recovery checkpoint

This is not a completed R2 and not a new replicate.
No new paid model request was made during this checkpoint.

- BIRD R2 journals retain 130 valid outcomes, P1 24, P2 17, with no duplicate valid task IDs.
- Spider immutable trial summaries retain 55 valid outcomes and 23 correct tasks.
- Controller progress files contain null/corrupt data; originals are preserved. Trial summaries and journals remain the recovery source.
- The previously observed airbnb001 process committed about 79 GiB privately and coincided with MemoryError/WinError 1450 in controllers. The causal SQL/materialization path is not yet fully diagnosed.
- All matching evaluation processes were confirmed absent on November 6; system memory has recovered.
- The account now reports about USD519.35 after a new credit grant. Historical accounting must use total_used deltas across the grant, not subtract available balances.
- User approved an 8 GiB limit per Spider trial process tree. The Windows Job Object component is implemented and passed three real-process, zero-model tests: normal stdout, allocation denial, and inherited descendant limits.
- The protected child is created suspended, assigned to the job before execution, then resumed. Resource-limit notifications are recorded separately. Peak counters are telemetry, not the enforcement predicate.
- Queue integration and checksum-bound metadata overlays were subsequently implemented. Original corrupt files are not overwritten.
- Active protected Spider-only segment: runs/latest_our_claude_repeats_20261105/replicate-02-spider-crash-recovery04.
- It retains 55 valid Spider outcomes (23 correct), and schedules only seven unfinished/infra cases. Five reference/scorer blocks remain disclosed.
- BIRD retains 130 valid outcomes, but cannot resume until Docker Server is restored. No Docker reset, image/volume deletion or automatic workaround of the denied cleanup was performed.
- Cumulative usage counters now handle credit grants in coordinator guards and audit reports; the monitor also uses them when available.
- Resource-limit exits are recorded as resource_blocked/unscored, never ordinary model errors or successful delivery.
- The targeted crash launcher is for this one recovery only; future continuation must include this segment's valid results, not replay its seven tasks blindly.
- Product code, prompts, scorer and 20-step policy are unchanged.

## Closed Spider R2 and independent Spider R3

The finite R2 recovery finished with 59 valid outcomes, 55 submissions and 23 correct tasks
over the fixed 67-task denominator (34.3%). Eight tasks remain explicitly unscored:
four reference preflight blocks, one scorer error (reddit001), and three 8 GiB resource
limits (airbnb001, nba001, atp_tour001). Correct outcomes comprise 15 modeled SQL
workflows, six supplied-input database reuses and two supplied-relation completions.
Mean/P50/P90 latency over the 59 valid records is 313.10/264.99/519.27 seconds;
this excludes resource and infrastructure failures and is not the entire cohort wall time.

experiments/start_independent_spider_r3.py verifies R2 owners have exited, then prepares
a fresh 67-task R3 with no retained R2 answers, four workers, the same 20-step policy
and the approved 8 GiB tree guard. It does not wait for unavailable Docker/BIRD.
BIRD R2 (130 valid retained) and BIRD R3 remain pending Docker recovery.
New R3 is runs/latest_our_claude_repeats_20261105/replicate-03.
Fifty-nine focused regression tests passed. Prior CLI measurements remain historical
baselines, not contemporaneous reruns.

Windows API references:
- https://learn.microsoft.com/en-us/windows/win32/api/winnt/ns-winnt-jobobject_extended_limit_information
- https://learn.microsoft.com/en-us/windows/win32/api/winnt/ns-winnt-jobobject_basic_limit_information
- https://learn.microsoft.com/en-us/windows/win32/api/winnt/ns-winnt-jobobject_associate_completion_port
