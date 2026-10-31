# Synthea Constraint Probe: Offline Preparation

## Why This Case

The completed Pendo pair did not exercise rejected-candidate feedback: the
newly generated guide result already satisfied its public key constraints.
Neither arm passed the whole task. Repeating Pendo therefore is not justified
as evidence for the feedback mechanism.

Synthea's captured first module SQL is a more direct diagnostic. Its requested
cost output has an explicit public not-null/unique cost_id declaration. The
saved SQL joins multiple event relations before returning transaction IDs,
which is a plausible route to duplicate IDs, not proof of the correct remedy.
No automatic DISTINCT, arbitrary key replacement or reference SQL is proposed.

## Actual Public-Source Entry Replay

The closed report's immutable summary hash and actual module request hash were
verified. The original public database hash matches its captured trial input;
all 37 exported alias/schema/table/count bridge records match the first module
invocation. The exact captured question, required columns, semantic context
and SQL were reused. This is not a claim to recreate every profile option or
mutable project state of the former generation.

With scripted model responses, the current real ExtractionEntry:

| Setting | Rows | Entry success | Rejected SQL feedback |
| --- | ---: | --- | --- |
| No explicit output contract | 18,075 | true | absent |
| Public cost output contract | 18,075 | false | present, full SQL preserved |

The second result reports 3,671 duplicate key groups involving 16,518 rows.
These are first-module observations, not the later final candidate's 1,248
duplicate-row observation. They must not be conflated.

Each arm used exactly one scripted generation response, zero actual HTTP/model
calls, zero additional repair calls and zero official scoring calls. Sources
and SQL were unchanged. This establishes rejection/feedback control flow only;
it does not show that a real model can fix the logic or pass the task.

## Frozen Full-Pipeline Pair

Both off/on offline gates passed, including actual Entry execution, DBT parse
and unmodified official gold self-match. Both arms use the same frozen source,
base harness, original public inputs, 20 shared requests, 8,192 output-token
policy, 600-second request protection, 1,800-second process protection and
360-second candidate scorer protection. There is no grace or automatic retry.
Only public output constraints and their ordinary rejection feedback differ.

The original preparation helper now accepts an explicit validated task ID;
its historical default remains Pendo. It still has no paid mode. Preparation
and actual task-loop tests pass 12/12. Prior paid archives are not overwritten.

The user subsequently approved routine inexpensive tests without repeated
permission prompts (call_ff887a59b7a0451f8cba51bbf733ea15). The Synthea paid pair
has started with its original frozen policy: 20 requests per arm / 40 total,
observed USD3 stop, no expansion or retry. The original closed USD20 validation
grant is not reset. No new dependency-context axis is mixed into this pair.
This known-failure diagnostic cannot replace or be spliced into fixed62 results.

The pair is now closed without expansion. Off has 20 starts/20 known-usage
terminal receipts, no HTTP errors, one submission and zero official correct.
Recorded task latency is 714.937 seconds; supervisor wall time is 724.703
seconds. Usage is 578,294 input / 11,218 output / 49,433 cached input tokens.

On was stopped by the predeclared 1,800-second infrastructure protection:
18 starts, 17 terminal receipts, one interrupted in-flight request, no final
submission/score. The completed requests all returned HTTP200 with known usage:
488,758 input / 5,111 output / 31,311 cached input tokens. The longest completed
HTTP call took 588.193 seconds. That measures HTTP elapsed time, not isolated
provider compute; its precise queue/network/generation attribution is unknown.
The interrupted request's usage and eventual billing remain unknown, not zero.

Observed account movement is USD0.861182; last recorded balance is USD170.802726.
These are cached account observations, not a final per-request invoice. The on
arm is unscored, NOT a valid zero outcome; the paired quality comparison is
null. No model/runtime change, additional retry or formal-score merge occurred.
The off candidate passes the declared structural checks with 5,228 rows but
is officially wrong, another concrete warning that passing such checks does
not certify business semantics. No paid worker remains from this pair.

## Evidence

- `runs/spider33_20261026/synthea_contract_handoff_replay_r1.json`
- `runs/spider33_20261026/synthea_public_contract_pair_r1/manifest.json`
- `runs/spider33_20261026/synthea_public_contract_pair_r1/runtime.zip`
- `runs/spider33_20261026/synthea_public_contract_pair_r1/preflight/off/preflight.json`
- `runs/spider33_20261026/synthea_public_contract_pair_r1/preflight/on/preflight.json`
- `experiments/spider33/replay_synthea_contract_handoff.py`
