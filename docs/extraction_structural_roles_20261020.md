# Structural Role And Result-Grain Validation

Historical implementation note: subsequent full-cohort verification reached
52/60. Current results and limitations are in
`docs/extraction_goal52_results_20261020.md`; live/unfinished statements below
describe earlier trials and are not the latest status.

## Scope And Acceptance

The objective remains at least 52 correct in one complete, unchanged 60-task
development run. Per-task unions and offline repairs are not a new score. The
best complete run is still 46/60 until a complete audited result proves otherwise.
No question, gold CSV, scorer, or input variant is changed. Product calls receive
only the question, datasource specifications and required output aliases.

## Measured Changes

Two zero-model role corrections close implementation gaps:

1. A record-aligned FK already present in the selected copy can replace an own-ID
   join without inserting another copy. Independent shared record anchors, at
   least two corroborating attributes, complete samples, and unique-parent/full
   child coverage are still required.
2. A child's own named ID cannot substitute for a repeated reference to a
   different named parent entity. Correction requires an independently supported
   parent identity, complete samples, a unique parent domain with at least three
   keys, and exactly one supported nonunique child reference. Ambiguous, outer,
   self-join, undocumented-arithmetic and incomplete cases remain unrepaired.

The optional `fast_singular_grain=True` implements the already documented
single-entity superlative convention using a declared lowest-identity tie rule.
It preserves predicates and existing ranking, adding only the unique output
entity identity as a tie breaker and a final LIMIT 1. An already ranked predicate
subquery does not itself limit the final joined rows. The policy requires a
fully observed, named, unique identity key. Plural/all-ties/per-group requests,
aggregates, multiple output entities, explicit semantic documentation,
ambiguous keys and already limited results are unchanged. It may differ from
an underspecified reference tie choice and is off by default pending validation.

These changes are audited in semantic-review histories with `model_calls=0`.
They never look up reference answers, fit numeric offsets, invent NULL, strip
text decorations, or change the model.

## Rejected Alternatives And Live Checks

The earlier name-competition reviewer made extra calls but corrected neither
observed binding; it is not enabled. A grain reviewer selected an unrequested
earliest complaint date and still failed the reference. No arbitrary date rule
is adopted. `fast_precision_review` remains off in the quality candidate.

| Run | Status | Correct | Mean seconds | Requests | Input / output tokens |
| --- | --- | ---: | ---: | ---: | ---: |
| precision_control6 | Complete pilot | 5/6 | 44.11 | 10 | 100028 / 10736 |
| precision_treatment6 | Complete pilot | 4/6 | 51.28 | 12 | 102996 / 15527 |
| lean_record60 | Rejected partial | 38/48 completed of 60 | 9.57 | 54 | 508742 / 13053 |
| structural_guard4 | Complete pilot, LLM grain review | 3/4 | 10.70 | 5 | 43872 / 1476 |
| structural_lean60 | Rejected partial | 34/44 completed of 60 | 13.86 | 51 | 372800 / 25207 |
| stable_grain4 | Complete pilot, local grain | 4/4 | 10.16 | 4 | 7616 / 2646 |

The two partial runs were stopped when the target was no longer reachable;
neither is a 60-task score. They had no API errors. They are not resumed with
changed code or selectively replaced answers. Different initial model outputs
mean pilot arm differences alone are not randomized causal effect estimates.

Offline replay of all 48 executable `lean_record60` records with both local
guards changed and corrected three failures with no regressions: one wrong
result grain and two wrong relationships. This is a reference-scored diagnostic
after product proposals were fixed, not a replacement score. All network calls
were prohibited during replay. Evidence is `lean_record60_grain_replay.json`.

`stable_grain60` is a fresh complete-cohort attempt with frozen source
`runs/extraction_goal52_20261019/stable_grain_src` (38 Python files),
format-adaptive context, column alignment, local role bridge and singular grain,
1200 generation tokens, two workers, 90-second request timeout, one-error
transport guard, and target futility stop 52. All LLM review and planning options
are off. Launch handle: 87310, October 20 10:19 local. Poll this actual handle
and inspect current records before making a completion claim.

The focused offline suite passes 270 tests. Before the final grain module was
added, the full archive passed 438 tests and retained nine historical BIRD
interactive-protocol failures; that agent file is byte-identical to the original
46/60 run's recorded hash. No claim of an entirely green archived suite is made.

All paid attempts are retained in per-run durable request ledgers, including
failed/rejected experiments. Pricing is not verified; USD cost is unknown,
not zero. Cached input is a subset of input tokens. Report request and token
totals separately from elapsed task time and do not equate provider model labels
with independent verification of the upstream weights.
