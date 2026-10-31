# Bounded extraction portfolio selection

## Purpose

Keep the established enhanced extraction route as the default. Test whether a
second independent route supplies useful complementary answers, rather than
assuming that making a single prompt longer improves every task.

The initial experiment reuses saved artifacts; it does not regenerate SQL or
claim a fresh end-to-end benchmark result. The fixed 62-task paired cohort has
16 enhanced successes, 14 control successes, 11 shared successes and 19 oracle
covered tasks. Oracle coverage is a ceiling, NOT a selector score. Reaching at
least 30% on this cohort requires 19/62. Actual choices must be frozen before
joining them with the old correctness labels.

## Reusable opt-in component

`src/tableflow/extraction/core/portfolio_selection.py` accepts two existing
artifact sets and an optional caller-owned judge callback. It does not invoke
the network, edit SQL, introduce a dependency, or change ExtractionEntry's
default behavior.

- Hard exclusion uses only observed non-delivery or verified caller constraints.
- Route names and historical score labels never appear in the judge prompt.
- The judge gets public requirements/documentation and both saved artifact sets.
- At most one judge request; no automatic repair, retries or tool execution.
- A selected id must identify an existing eligible candidate.
- Decisions require a literal public-evidence quote; this is provenance checking,
  NOT proof that the selected business logic is correct.
- Abstention, malformed answers, unsupported quotes and unavailable judges keep
  the eligible default. Oversized contexts are not silently truncated.
- Passing execution or output-shape checks never certifies semantic correctness.

## Fixed archived-artifact experiment

`experiments/spider33/run_portfolio_selection.py` prepares the same public
contexts for both candidates, preserves full saved SQL/config edits, uses
hash-based A/B ordering, and records prompt hashes and frozen runtime files.
Candidate edits are paired with the final saved module SQL, not merely the
outer agent's proposed SQL. Unchanged project files are shared; the prompt
explicitly states that it is not a complete project or an execution oracle.

The user approved at most 62 one-shot selection calls, four workers, no SQL
regeneration, no paid retries, and stopping new dispatch at an observed USD2
account delta. In-flight requests can exceed that stop-dispatch threshold.
Every HTTP attempt has a write-ahead journal, durable payload hash, completion
or exception record, and usage when available. Unknown usage is not zero cost.
The account delta is not a per-request invoice.

Nine pairs can be resolved without a judge from artifact availability; the
remaining 53 have two deliveries. The offline preflight and live decisions
are kept in fresh directories under `runs/spider33_20261022/portfolio_blind_*`.

The first live leg observed one 81.8s response and one local 90s timeout. It
made two model requests and stopped conservatively. The second leg only
continues previously unattempted tasks with identical packets and a 180s read
timeout; all four first-leg choices are retained. It never retries the timed-out
task. The original account snapshot remains the shared USD2 budget reference.
The first leg's terminal `grant_closed` field denotes that leg's shutdown;
continuation uses the same original approval, not an additional 62-call grant.

## Deployment and latency boundaries

This experiment validates selection only. It does not implement or measure a
fresh dual-generator production pipeline. In a future live portfolio, parallel
latency is roughly the slower branch plus selection overhead, while generation
cost and total requests include BOTH branches. Do not call two 20-step branches
a single 20-step experiment or treat reused generation as free in production.

The heavy SemTabla schema-filter weights are not a prerequisite for this test.
Local lightweight retrieval should first demonstrate recall/quality gains over
existing public-context retrieval before adding model loading, GPU contention,
or aggressive table/column pruning to the default route.

## Verification

The selector and archive replay tests cover invalid replies, abstention,
unsupported citations, non-delivery, request-size refusal, no retries, safe
archive paths, final SQL versus proposed SQL, and separation of score labels
from judge packets. Together with output-contract, candidate and context tests,
75 tests passed before the selection continuation started.

Results are recorded after the choices become terminal; the baseline and raw
official scores are never overwritten. This component stays opt-in unless the
measured trade-off justifies promotion.

## Completed result

All 62 pairs were processed. Nine had fewer than two deliveries; 53 received
one judge request each across the two linked legs. There were 52 HTTP200 replies
and one90s read timeout whose token usage is unknown, not zero. All 53 attempts
have terminal ledger records; none were retried. The shared observed account
delta was USD0.564254; last observed balance USD211.495828.

The judge frequently wrapped valid JSON in a single Markdown code fence. The
initial strict decoder treated that as a format failure. Before reading the
full-cohort labels, a transport-only rule was fixed to decode exactly one whole
JSON fence, rejecting extra prose, multiple objects and truncated responses.
Saved responses were decoded offline without new model requests. The replay
loads the verified original selector from frozen_runtime.zip; raw replies,
initial choices and source score labels remain intact.

| Quantity | Result |
| --- | ---: |
| Fixed paired tasks | 62 |
| Enhanced default | 16/62 (25.8%) |
| Blinded selection after transport decoding | 15/62 (24.2%) |
| Rescued from the default's errors | 0 |
| Lost default successes | 1 |
| Oracle candidate coverage, not selector accuracy | 19/62 (30.6%) |
| Existing candidates chosen by judge | 37 |
| Judge abstentions | 10 |
| Unsupported public citations, retained default | 5 |
| Transport timeout, retained default | 1 |

The lost success was shopify002: the judge preferred explicit complex joins
over a simpler projection from a prepared upstream relation. Its explanation
treated the absence of visible join implementation as evidence against that
candidate. It had not verified the upstream relation's actual meaning/output.
This is evidence against this context-limited text-only selector, not proof that
heterogeneous generation is ineffective. Candidate context included public
descriptions and edited SQL/config, but not full upstream expansion, data-level
execution evidence or a complete physical source schema. That limitation must
be corrected before making stronger claims about a semantic judge.

The old-only successes xero001 and quickbooks003 were not recovered; the judge
preferred the enhanced artifacts. For marketo001, its proposed switch was not
accepted because the supplied citation combined separate statements rather than
quoting one literal public span. The gate is NOT relaxed after seeing its label.

Known reported usage was525673 input and23538 output tokens; the timed-out
request has unknown usage. Successful-request latency mean25.28s, median12.15s
(excluding the timeout, not an end-to-end dual-generator latency estimate).
Original generation cost is reused for this diagnostic only and would count in
a live portfolio.

Final choices and report:
`runs/spider33_20261022/portfolio_blind_decoded_verified_r1/selection_report.json`.
Keep the16/62 default unchanged. No additional paid evaluation remains running.
The selector, decoding fix, replay harness and negative result are retained for
future work; this is not a30% version and is not promoted.

Final focused regression suite after the decoding integration:86 passed.
