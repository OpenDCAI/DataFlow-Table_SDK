# Extraction: Lightweight Evidence and Format-Adaptive Evaluation

## Outcome

The complete, fixed HDRBench development cohort scored **46/60 (76.7%)**,
with **60/60 executable results**. This meets the 45/60 development target.
The scorer was not changed. Results were not assembled from different variants
or selected using reference answers. Only one verified HTTP read-timeout task
was retried; both attempts and their costs remain in the ledger.

This is one development run, not a held-out or stable production-quality claim.
The new strategy is opt-in via `fast_context_mode="format_adaptive"`.
The default remains `adaptive`; the exact historical lightweight implementation
is retained separately under `runs/extraction_goal45_20261018/frozen_control_src`.

## What Changed

1. Profile up to 128 already-loaded rows independently of the two prompt examples.
   Retain sampled row coverage, uniqueness, fanout, and each side's completeness.
   A sample is not described as a verified database relationship.
2. For the lightweight candidate packet, omit the heuristic recommended source
   plan. Preserve the full base schema rather than aggressively removing tables.
3. For the grounded packet, replace flat JOIN equalities and synthetic semantic
   confidence with bounded relationship and anonymous-column observations.
   Deduplicate edges and cap contributions per table pair so one pair does not
   consume the whole eight-edge budget.
4. Supply tested, format-only normalization expressions. The expression handles
   prefixes, padding and integral decimal representations without floating-point
   key rounding or backslash-heavy SQL. It rejects fractional and malformed keys.
   A compatible format does not establish entity identity.
5. Select the grounded packet only when a retained normalization candidate has
   observed full inclusion into a complete, sampled-unique domain. Otherwise use
   the lightweight candidate packet. No task IDs, difficulty levels, hidden
   transformation manifests or reference answers are used for routing.

Routing makes no additional model request. The initial model output cap remains
1,200 tokens and the existing conditional `evidence_v2` repair budget is unchanged.
The semantic-planning and semantic-review experiments remain disabled.
The 128-row profiling bound does not imply that the datasource loader reads only
128 rows from disk; large-file I/O still needs separate validation.

These choices draw on relevant-context retrieval and execution validation in
[CHESS](https://arxiv.org/abs/2405.16755), while avoiding premature schema removal
given the counterevidence in
[The Death of Schema Linking?](https://arxiv.org/abs/2408.07702).
Those papers motivate hypotheses; they do not establish this implementation's gains.

## Complete Results

Same 15 question families, four variants each, requested model `claude-sonnet-5`.
The contemporaneous control and treatment both used two workers. Provider model
labels were recorded; the underlying model weights cannot be independently verified.

| Run | Correct | Executable | Mean final-attempt time | API requests | Input tokens | Output tokens |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Historical lightweight baseline | 39/60 | 58/60 | 26.18 s | 71 | 307,806 | 72,572 |
| Earlier same-code baseline repetition | 43/60 | 58/60 | 21.91 s | 73 | 612,726 | 68,489 |
| Frozen lightweight baseline repetition | 35/60 | 57/60 | 13.59 s | 78 | 125,645 | 50,891 |
| Format-adaptive, complete evaluation | **46/60** | **60/60** | **13.48 s** | **70** | **199,913** | **39,979** |

| Variant | Frozen baseline | Format-adaptive |
| --- | ---: | ---: |
| l0 | 13/15 | 12/15 |
| l1 | 12/15 | 14/15 |
| l2 | 9/15 | 11/15 |
| l3 | 1/15 | 9/15 |

The paired comparison has 12 gains and one loss, but it is sequential and
contains model/provider variability. The same frozen baseline scored 39, 43
and 35 across different runs. Do not attribute the full difference to code.

The new route was used on 10 tasks, seven correct; the lightweight route was used
on 50 tasks, 39 correct. This split is descriptive, not an independent ablation.
The diagnostic cohort scored 14/18 with candidates, 14/18 with grounded evidence
everywhere, and 16/18 with routing. The routing cohort's two gains over candidates
were both on its lightweight path, so the pilot alone did not prove routing helped.

## Time and Cost Accounting

- Final-attempt mean / P50 / P90: 13.48 / 7.64 / 27.36 seconds.
- All-attempt mean per unique task, including the superseded timeout: **15.01 seconds**.
- Requests: 69 successful responses and one read-timeout; no unfinished request journals.
- Input 199,913 includes 63,921 cached tokens; uncached input is 135,992.
- Output: 39,979 reported tokens. The timed-out request has unknown usage, not zero cost.
- Dollar cost is unknown without verified gateway prices and the missing usage.
  Known-token cost is `(135992 * input_price + 63921 * cached_price +
  39979 * output_price) / 1000000`, plus any charge for the unknown-usage request.

Against the frozen repetition, input increased about 59%, output decreased about
21%, and request count decreased from 78 to 70. Thus this is not a proven API
cost reduction. Historical gateway accounting and speed also varied substantially.

Across all goal-iteration experiments, probes, interrupted runs and controls,
the retained ledger contains 653 requests, 11 errors/unknown-usage responses,
2,262,688 reported input tokens and 450,641 output tokens. Cached input is a subset
of input. These totals are broader than the final version's evaluation.

## Verification and Remaining Risks

- All 60 stored scores reproduced in an offline audit with HTTP forbidden.
- The fixed cohort matches exactly; all 33 runtime Python file hashes match
  the evaluated source, and records point to the intended public Extraction entry.
- No latest task has an infrastructure error; the one earlier timeout is preserved.
- Targeted offline checks: **162 passed**. The broader archived suite previously
  reported 338 passed and nine known BIRD interactive-protocol failures; it was
  not fully green. Later edits added reporting tests, not BIRD protocol fixes.
- Four correct l3 results used non-reference copies/alternative tables. One museum
  answer includes all-null opening hours and an inferred arithmetic join. These
  matches may be coincidental and require semantic review; do not call them proof
  of reliable source identification. The runtime did not receive reference metadata.
- Four photo-task variants still fail the unchanged reference scorer, with the
  previously identified question/reference disagreement. They were not adjusted
  to improve this score. Other failures still include field binding, source choice,
  relation identity and superlative/tie interpretation.
- The developer has repeatedly inspected these 60 tasks. A new family-level
  held-out cohort and a repeat run are required before making publication claims.

## Reproduce and Inspect

```python
from tableflow.extraction import ExtractionEntry

entry = ExtractionEntry(
    model_name="claude-sonnet-5",
    fast_model_name="claude-sonnet-5",
    pipeline_mode="hybrid",
    fast_context_mode="format_adaptive",
)
```

Relative paths below are rooted at `DataFlow-Table_SDK-extraction-dev`:

- Final run: `runs/extraction_goal45_20261018/format_adaptive60/`
- Evaluated source archive: `runs/extraction_goal45_20261018/format_adaptive_source.zip`
- Offline score/source diagnosis: `runs/extraction_goal45_20261018/format_adaptive60_audit.json`
- Paired comparison: `runs/extraction_goal45_20261018/format_adaptive60_comparison.json` and `.md`
- All-experiment accounting: `runs/extraction_goal45_20261018/iteration_accounting.json`
- Fixed-cohort runner: `packages/tableflow-bench/extraction/scripts/run_extraction_baseline.py`

No further paid evaluation is left running. No files were committed or uploaded.
