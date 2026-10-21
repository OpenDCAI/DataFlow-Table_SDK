# Extraction Routing Comparison Protocol

## Fixed Comparison

Two sequential runs over the same 60 HDRBench development tasks (15 original
variant-A case families, l0-l3). The control is the current improved public
hybrid implementation, including its existing adaptive evidence selection;
it is NOT artificially changed to always-full evidence. Its source is frozen
in `runs/extraction_routing_compare_20261017_before.zip`.

The treatment adds explicit lean/expanded initial context routing and a
conservative result-evidence escalation check. Both use `claude-sonnet-5`,
four workers, one fast attempt, the existing 1,200 fast output limit, and the
same evidence_v2 repair budgets (four SDK turns, existing evidence/submission
limits). No answer-quality failure is retried or cherry-picked.

Initial routing must only use the question, required aliases and public
schema/data evidence. It must not use difficulty level, benchmark identity,
dirty mappings, reference results or observed control outcomes. Relevant
opaque columns, unresolved/ambiguous output bindings and missing join hints
retain expanded evidence. Clearly resolved cases use the full base schema
without the extra planning packet. No extra LLM decides which route to use.

Post-result escalation must not use a blanket risk score or self-reported
confidence. Missing outputs/execution failures retain existing repair.
Additional triggers must be specific observed inconsistencies, with local
null-origin evidence excluding legitimate source nulls and explicitly
optional joins. An observational repair must preserve the original valid
result if the repair produces no valid candidate or leaves the same measured
issue unresolved. There is at most one repair phase, not a new retry loop.

## Measurements

- Answer match, execution success and l0-l3 breakdown, always with coverage.
- Mean, median and p90 end-to-end task latency; total wall time where known.
- All gateway requests and errors, including failed attempts, with write-ahead
  journals reconciled against completion ledgers.
- Provider input/output/cached tokens; unknown usage is explicitly counted.
  Dollar cost is unknown unless a verified gateway price is available.
- Initial prompt size, lean/expanded proportions, repair proportion and
  repair reasons, plus paired gains and losses.
- HTTP time versus residual task time, to help distinguish context/routing
  effects from gateway variability without claiming causal identification.

This is a development comparison, not an independent held-out result. The
same tasks have informed previous debugging. One sequential run per variant
does not isolate provider variability or establish statistical superiority.
Do not change routing thresholds based on the resulting score and report a
rerun as if it were the original fixed experiment.
