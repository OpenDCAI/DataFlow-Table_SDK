# Extraction Routing Comparison Results

## Conclusion

The opt-in routed variant was faster in this sequential development test,
but its total answer match was lower: **36/60 versus 39/60**. It is not a
validated accuracy-preserving replacement, and the SDK default remains
`adaptive`. No additional paid reruns were made to select a better score.

The 27 tasks assigned to the lean path showed no paired losses (25/27 to
26/27). All five paired losses occurred among the 33 tasks that retained
expanded evidence (14/33 to 10/33). This supports further investigation of
lean routing, but does not establish safety on unseen tasks or identify the
cause of the expanded-path variation.

## Setup

- Identical fixed 60 HDRBench development tasks: 15 variant-A case families,
  each at l0-l3. These are development cases previously used for debugging,
  not independent BIRD/Spider formal or held-out test results.
- Control: current improved hybrid SDK, preserving existing adaptive
  planning. It was not inflated to always-full evidence for this comparison.
- Treatment: opt-in `fast_context_mode="routed"`, preserving the complete
  base schema, expanding only on observed schema ambiguity and retaining
  the existing repair path, plus conservative post-result review triggers.
- Same `claude-sonnet-5`, four workers, fast output limit 1,200, one fast
  attempt, evidence_v2 repair with four SDK turns and unchanged evidence/
  submission limits. No answer-quality retry or outcome cherry-picking.
- Control ran first, then treatment. Both completed without HTTP errors or
  usage gaps; all request-start entries reconcile with completion entries.
- Policy rules were fixed in `extraction_routing_protocol_20261017.md`
  before the complete control result was available. No benchmark IDs,
  difficulty labels, dirty mappings or reference answers enter routing.

## Main Results

| Metric | Improved control | Routed |
| --- | ---: | ---: |
| Tasks completed | 60/60 | 60/60 |
| Answer match | 39/60 (65.0%) | 36/60 (60.0%) |
| Execution success | 58/60 (96.7%) | 58/60 (96.7%) |
| Mean task latency | 26.18 s | 16.23 s |
| P50 task latency | 19.47 s | 7.73 s |
| P90 task latency | 53.17 s | 36.97 s |
| Request-journal wall span | 414.40 s | 249.44 s |
| Gateway requests, all phases | 71 | 73 |
| HTTP errors / missing usage / unfinished attempts | 0 / 0 / 0 | 0 / 0 / 0 |
| Input tokens, including cached subset | 307,806 | 492,736 |
| Cached input tokens | 16,503 | 180,358 |
| Uncached input tokens | 291,303 | 312,378 |
| Output tokens | 72,572 | 33,950 |
| Mean initial message size | 6,154.60 chars | 5,882.52 chars |
| First response reached output limit | 39/60 | 10/60 |
| Tasks entering repair | 8/60 (13.3%) | 9/60 (15.0%) |

Mean latency fell 38.0%; answer match fell 5 percentage points. Message size
fell only 4.4%, whereas output tokens fell 53.2%. The observed latency gain
therefore must not be described simply as the consequence of shorter
prompts. HTTP time per task fell from 25.54 to 15.65 seconds; residual task
time changed only from 0.64 to 0.58 seconds. Provider/model variability,
cache behavior and generated-answer length remain confounders.

Both runs requested and received the model label `claude-sonnet-5` on every
request. This verifies the returned API label, not upstream model identity.
Response lengths differ substantially even with unchanged output limits;
the study does not isolate why. A single sequential run is insufficient to
claim statistically established superiority or equivalence.

## Accuracy Breakdown

| Difficulty | Control | Routed |
| --- | ---: | ---: |
| l0 | 13/15 | 13/15 |
| l1 | 13/15 | 14/15 |
| l2 | 10/15 | 7/15 |
| l3 | 3/15 | 2/15 |

| Tasks grouped by treatment route | Tasks | Control correct | Routed correct | Paired gains | Paired losses |
| --- | ---: | ---: | ---: | ---: | ---: |
| Lean | 27 | 25 | 26 | 1 | 0 |
| Expanded | 33 | 14 | 10 | 1 | 5 |

The five losses were inspected from saved SQL without new model calls:

- Museum l2: substituted `field_64` for the prior `field_110` opening-hours
  binding. The query still executes; empty-result detection cannot catch it.
- Royal-family l2: projected an ID as the requested details. The earlier
  audit also cautioned that matching a null-heavy reference need not prove
  correct source semantics; match remains the same original metric here.
- Flight l3: replaced a working normalized-ID airport relation with a
  different city/company chain, producing a wrong relation.
- Store 00543 l2: added unrequested DISTINCT, changing required row
  multiplicity before the five-row cutoff.
- Store 00544 l3: joined a support-representative field to customer IDs,
  instead of the normalized customer-ID relation.

One gain was a dirty-key relation change; the other used ORDER BY/LIMIT
instead of returning all tied minimum-price complaints. The prior audit
identified tie ambiguity in that task, so this gain is an answer-match
change, not evidence of improved general tie handling.

The treatment's nine repair entries were eight empty-result cases and one
failed fast execution. The new null/duplicate observation triggers did not
activate on this cohort. Their behavior is unit-tested, but this experiment
does not demonstrate a live accuracy benefit from those post-result gates.

## Cost Interpretation

No verified gateway price is configured, so **neither run has an established
dollar cost**. SDK convenience fields returning zero for an unpriced model
are not treated as the actual bill. Raw provider usage is retained for all
144 requests, with no unresolved or unreported-usage attempts.

For prices per million tokens `U` (uncached input), `C` (cached input) and
`O` (output), on the assumption that the gateway bills these returned usage
categories directly:

```text
Control USD = (291303*U + 16503*C  + 72572*O) / 1000000
Routed USD  = (312378*U + 180358*C + 33950*O) / 1000000
Difference  = (21075*U  + 163855*C - 38622*O) / 1000000
```

The treatment used 7.2% more uncached input, substantially more reported
cached input, and less output. It cannot be called cheaper without actual
pricing/billing semantics. In particular, larger reported input despite
smaller visible message character counts must not be interpreted as local
prompt growth alone; usage is provider-reported, and tool definitions,
caching and provider-side framing can affect the relationship.

## Reproducibility

- `runs/extraction_routing_compare_20261017/control/`: control task records,
  product results, immutable-at-run source hashes, request ledgers and summary.
- `runs/extraction_routing_compare_20261017/routed/`: corresponding treatment
  artifacts, including per-task routing and repair decisions.
- `runs/extraction_routing_compare_20261017/comparison.json`: reconciled
  paired metrics and all seven changed cases, including generated SQL/rows.
- `runs/extraction_routing_compare_20261017/comparison.md`: generated table.
- `runs/extraction_routing_compare_20261017_before.zip`: pre-treatment source.
- `runs/extraction_routing_compare_20261017/routed_source.zip`: tested source.
- `packages/tableflow-bench/extraction/scripts/compare_extraction_routes.py`:
  reproducible aggregation; validates cohort and request accounting IDs.

No code was committed or pushed. The experiment is complete; no evaluation
workers were left running. The next improvement should target the measured
dirty-column/key and multiplicity errors rather than blindly enlarging
every prompt or enabling a broad model-confidence gate.

Offline verification: **110 specialized tests passed**; the complete
extraction suite has **292 passed and the same 9 known BIRD protocol test
failures**, with no new failures. The full test receipt is
`runs/extraction_routing_compare_20261017/regression.xml`.
