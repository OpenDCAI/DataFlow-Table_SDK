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
