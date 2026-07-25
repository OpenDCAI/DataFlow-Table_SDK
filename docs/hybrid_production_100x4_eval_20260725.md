# Hybrid Production Pipeline 100x4 Evaluation

## 1. Purpose

This evaluation validates the production Hybrid extraction pipeline after:

- Enabling Hybrid as the default route.
- Moving deterministic Core schema, join, execution, and output-contract
  capabilities into Direct Path.
- Restricting Claude SDK to targeted plan validation and repair.
- Removing benchmark-level-based system routing.
- Adding generic Parquet compatibility fallback.

No HDR-Bench case, datasource construction, gold result, or scorer was changed.

## 2. Settings

| Item | Value |
| --- | --- |
| Backend | Hybrid |
| Model | GLM-4-Flash |
| Benchmark | `hdrbench_full150_v1` |
| Cases | First 100 |
| Levels | `l0,l1,l2,l3` |
| Variant | A |
| Total tasks | 400 |
| Direct attempts | 1 |
| Claude repair max turns | 3 effective |
| Semantic judge | Off |
| Native fallback | Not used |
| Case timeout | 180 seconds |
| l0-l2 case delay | 2 seconds |
| l3 retry case delay | 10 seconds |

The first combined run completed l0-l2. The initial l3 pass was stopped after
repeated gateway rate limits began contaminating cases. l3 was then rerun from
the beginning with a longer case interval. Only the complete retry is included
below.

Result files:

- `glm_flash_hybrid_production_100x4_20260724/l0_results.json`
- `glm_flash_hybrid_production_100x4_20260724/l1_results.json`
- `glm_flash_hybrid_production_100x4_20260724/l2_results.json`
- `glm_flash_hybrid_production_l3_100_retry_20260725/l3_results.json`

## 3. Overall result

| Metric | Result |
| --- | ---: |
| Tasks | 400 |
| Execution success | 293/400 (73.25%) |
| Exact match | 168/400 (42.0%) |
| Average task latency | 23.27s |
| P50 latency | 10.72s |
| P90 latency | 48.69s |
| Input tokens | 10,579,443 |
| Output tokens | 108,930 |
| Total tokens | 10,688,373 |
| GLM-4-Flash API cost | $0 under current pricing |
| GPT-4.1 price sensitivity | approximately $22.03 |

Match result distribution:

| Result | Count |
| --- | ---: |
| `exact_match` | 168 |
| `result_empty` | 101 |
| `row_count_mismatch` | 74 |
| `partial_match` | 51 |
| `case_timeout` | 6 |

## 4. Results by level

| Level | Success | Exact match | Average | P50 | P90 | Tokens |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| l0 | 92% | 72% | 13.90s | 10.49s | 31.27s | 1,006,244 |
| l1 | 91% | 70% | 11.96s | 8.88s | 30.07s | 1,166,774 |
| l2 | 83% | 25% | 13.56s | 8.33s | 32.85s | 1,782,912 |
| l3 | 27% | 1% | 53.66s | 37.63s | 119.16s | 6,732,443 |

l0 and l1 remain close, which is consistent with their similar clean-schema
input. The upgraded Direct Path materially improves l2 compared with the
previous Core result. l3 remains the dominant quality, latency, and token
bottleneck.

## 5. Hybrid routing analysis

| Metric | Result |
| --- | ---: |
| Recorded escalations | 112/400 (28.0%) |
| Selected Direct result | 282 |
| Selected Claude repair | 11 |
| Repair rejected | 101 |
| Timeout before phase selection | 6 |
| Exact matches from Direct | 162 |
| Exact matches from repair | 6 |

Among recorded escalations, Claude repair recovered only 6 exact matches:
an exact-recovery rate of 5.36%. It produced five additional executable but
non-exact results.

Direct Path produced 162 exact matches among 282 accepted results. The other
120 accepted results were executable and satisfied the output contract but
were semantically wrong according to gold. This is the main current gate
limitation: without benchmark answers, row-count and partial-result errors
cannot be detected by checking only execution success, non-empty output, and
required columns.

Repair input tokens totalled 9,356,218, or 88.44% of all input tokens. The
current repair path therefore consumes most of the token budget while adding
only six exact matches.

## 6. Comparison with previous formal runs

| Pipeline | Success | Exact match | Average latency |
| --- | ---: | ---: | ---: |
| Core + GLM-4-Flash | 78.0% | 38.0% | 8.72s |
| Claude SDK + GLM-4-Flash | 59.2% | 28.7% | 38.84s |
| Hybrid + GLM-4-Flash | 73.25% | 42.0% | 23.27s |

Compared with Core, Hybrid gains 4.0 exact-match percentage points but loses
4.75 execution-success points and is approximately 2.67 times slower.

Compared with full Claude SDK, Hybrid gains 13.3 exact-match points, gains
14.05 execution-success points, and reduces average task latency by about
40.1%.

Per-level exact-match comparison with Core:

| Level | Core | Hybrid | Difference |
| --- | ---: | ---: | ---: |
| l0 | 73% | 72% | -1 point |
| l1 | 71% | 70% | -1 point |
| l2 | 8% | 25% | +17 points |
| l3 | 0% | 1% | +1 point |

The Core run predates the strict nocache rerun, so the latency comparison is
directional rather than a final controlled claim. The benchmark cases and
high-level datasource/scoring settings are otherwise aligned.

## 7. Reliability notes

l0 and l1 had no HTTP errors or timeouts. l2 had two transient HTTP errors and
no timeout. The complete l3 retry recorded 23 HTTP errors and six 180-second
timeouts. Some errors recovered inside the same case; timeout rows do not
retain complete Hybrid phase metrics.

Consequently:

- The 42.0% exact score is the observed deployment result under current
  gateway conditions.
- l3 latency includes retry/backoff overhead and should not be interpreted as
  pure model inference latency.
- l3 exact match may be a lower bound because six cases ended at the configured
  timeout.
- The repeated rate limits are themselves a production concern caused by
  large multi-turn repair contexts.

## 8. Conclusion

Enabling Hybrid is justified relative to full Claude SDK: it is both more
accurate and substantially faster. The upgraded Direct Path is responsible for
most of the quality and almost all low-latency successes.

Hybrid does not yet dominate Core on both axes. It currently improves overall
exact match, primarily through l2, but remains much slower because unsuccessful
Claude repairs are expensive.

The next optimization should not add more general Claude turns. It should:

1. Improve Direct semantic binding and planning confidence on ambiguous
   schemas.
2. Add a generic semantic-risk gate so suspicious non-empty Direct results can
   be reviewed without using gold.
3. Give repair a compact, evidence-focused context instead of the full repeated
   schema payload.
4. Skip or sharply limit repair when the failure class historically has very
   low recovery probability.

These changes should be evaluated as a new paired experiment rather than mixed
into this baseline.
