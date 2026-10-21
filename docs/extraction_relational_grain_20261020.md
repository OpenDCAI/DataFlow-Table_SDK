# Extraction: Remaining Errors and Relational Identity

## Verified Scope

The fixed development cohort is unchanged: 60 HDRBench variants from 15
families, with the original questions, inputs, scorer and denominator. The
subsequent full run completed at 52/60 and passed independent audits; see
`docs/extraction_goal52_results_20261020.md`. The following pilot and stopped-run
evidence is retained at its original scope, not merged into that full score.

The preceding `text_property60` candidate stopped scheduling at 53 completed,
44 correct, 53 executable SQL results and zero API failures. Nine errors made
52/60 unreachable. Offline rescoring reproduced every recorded result. Its
mean completed-task latency was 14.50 seconds; 58 requests used 134663 input
and 42022 output tokens (8577 cached input, a subset of input). Dollar cost is
unknown without verified gateway rates. The unrun seven tasks are not failures.

## Error Findings

| Error | Count | Observation |
| --- | ---: | --- |
| Question/reference conflict | 4 | The mountain-photo question asks for photo IDs/names. Reference SQL instead returns mountain IDs/names and adds an unstated height > 4000 predicate. Scores are retained, not corrected by leaking the reference into the agent. |
| Anonymous property binding | 1 | Apartment l2 projects an apartment identifier as facility code and filters room count instead of bedroom count. |
| Missing relationship/source choice | 2 | Royal l3 omits the royal relation; store l3 uses a competing invoice copy and postal-code join. |
| Singular output grain | 1 | Complaint l3 emits six staff rows instead of one, despite an already existing minimum-price condition. |
| Unrequested DISTINCT | 1 | Store l2 changes ranked purchase-record semantics. Removing only DISTINCT in an offline counterfactual reproduces the expected answer. This is diagnosis, not a new scored model attempt. |

Local edits already present in that run rescued four saved original SQLs and
regressed none in before/after replay. This conditional result does not
attribute differences in initial model generation or prompting to local code.

## New General Mechanism

The opt-in singular-extremum tie convention previously recognized only
physically named identity keys. It now also permits an anonymous key that is
already the parent side of a verified existing JOIN. Requirements are complete
bounded observations, non-null unique parent values, complete child inclusion,
one unambiguous key and a matching raw or supported lossless key comparison.
Outer joins, arithmetic, lossy casts, self joins, ambiguous alternatives and
incomplete observations do not authorize the fallback. Existing joins, filters
and ranking are preserved. The policy only adds the stable identity tie-break
and a final LIMIT 1 for a singular extremum request.

This is a declared deterministic tie convention, not evidence that an
underspecified question uniquely determines a particular tied entity. Explicit
semantic documentation disables the implicit convention. It neither recovers
hidden field names nor infers new business relationships from numeric overlap.

Offline replay of all 53 preceding results changed only complaint l3, made it
correct and changed no correct result. The mechanism adds no model requests.
The focused suite passes 299 tests, including incomplete/ambiguous/null/lossy
and outer-join negative cases. A separate fresh four-task difficult-case pilot
passes 4/4 with four requests, mean 21.13 seconds, 21411 input / 3726 output
tokens, zero cached input and zero API errors. These are pilot evidence only.

## Full Verification Complete

Run: `runs/extraction_goal52_20261019/relational_grain60`.
Frozen source: `runs/extraction_goal52_20261019/relational_grain_src`, 39 Python files.
Model: requested/reported `claude-sonnet-5` through the existing authorized gateway.
Underlying provider weights cannot be independently verified.

Configuration: hybrid ExtractionEntry, format-adaptive context, column
alignment, local role bridge, singular grain and descriptive binding enabled.
Semantic planning, extra model review and precision review are disabled.
Two workers, generation budget 1200, 90-second request timeout, stop after the
first infrastructure request failure, and development futility target 52.
Every request, unsuccessful attempt and completion is retained in the run
journal. Benchmark reference information is used only in offline diagnosis.

The run completed 60 tasks, with 52 correct and all 60 SQLs executable. Independent
scoring, SQL-result replay and all 39 source hashes verified. Main-run accounting
is 63 requests, zero errors or missing usage, 149493 input / 47426 output tokens,
17180 cached input and no unfinished requests. Mean latency is 14.76 seconds.
Final caveats, reproduction and complete experiment accounting are in the report
linked above. The required focused suite now also covers the stronger audit.
