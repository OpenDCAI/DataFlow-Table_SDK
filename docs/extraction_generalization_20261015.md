# General extraction improvements

Date: 2026-10-15. Workspace branch: `dev/extraction-paper-20261015`.
Changes are local and have not been committed or pushed.

This is the measured v1 report. A later adaptive-evidence/contract revision
and its validation limitations are documented in
`extraction_latency_and_policy_20261015.md`; do not attribute the v1 quality
result below to that revised source.

## Product Integration

These improvements run through the ordinary `ExtractionEntry.extract` entry,
including callers in the system pipeline. They do not require a benchmark mode.

| General problem | Product change |
| --- | --- |
| Model JSON includes fences, prose, nested objects or advisory fields of the wrong type | Shared JSON-object decoder and generation-plan normalization; malformed advisory bindings no longer crash otherwise usable SQL |
| SQL executes but removes meaningful duplicate rows or guesses JOIN keys | Shared generation/repair guidance preserves multiplicity and requests schema/value-backed decisions |
| Multi-table tasks need evidence even when column names look clean | Adaptive planning now includes semantic and datasource evidence for multi-table schemas |
| Clearly requested ordering or top-N is omitted | A question-derived contract returns recoverable feedback to the agent; it does not rewrite SQL or invent results |
| Agent repeats an already failed SQL statement | Normalized failed-query fingerprints avoid executing the same failure again and request a changed assumption |
| A later failed query leaves an earlier success available | Clear stale execution success before every new attempt |
| Keyword filtering rejects harmless strings or identifiers | Parse a single read-only query AST rather than rejecting keyword substrings |

Question-contract checks currently recognize a limited set of English ordering
and numeric top/first/last expressions. Time-window and text-slice expressions
are excluded. Unrequested DISTINCT is advisory, not a mandatory rejection.
These are conservative omission checks, not a semantic correctness oracle or
a database security sandbox. `semantic_contract_mode="observe"` records checks
without blocking; `"off"` disables them; the current default is `"enforce"`.

Not migrated: BIRD action coins, simulator/scorer feedback, task-specific SQL,
Spider DBT artifact conventions, CLI protocol bridges, task deadlines, grace
submission, or the 20-request evaluation harness. The product's existing turn
and response-token defaults were not increased for this comparison.

## Controlled Development Check

Both runs use the same fixed 15 original HDRBench variant-A cases, four levels
per case (60 tasks), seed `20261015`, four isolated workers, public hybrid entry,
and `claude-sonnet-5` in both fast and repair phases. Gold is only read by the
external scorer after extraction. No task ID or gold answer is used in product
logic. All failures remain in the aggregate; there is no best-of selection.

| Metric | Restored baseline | Generalized product |
| --- | ---: | ---: |
| Answer match | 32/60 (53.3%) | 38/60 (63.3%) |
| Execution success | 55/60 (91.7%) | 58/60 (96.7%) |
| Mean task latency | 12.58 s | 27.21 s |
| P50 task latency | 7.58 s | 17.83 s |
| P90 task latency | 20.14 s | 60.03 s |
| Upstream requests | 80 | 74 |
| Request errors / missing usage | 0 / 0 | 0 / 0 |
| Input tokens, including cached | 146,615 | 420,530 |
| Cached input subset | 39,371 | 137,219 |
| Output tokens | 53,550 | 57,522 |
| Verified USD cost | Unknown | Unknown |

Percentiles use linear interpolation. Cached tokens are included in input,
not added again. No verified gateway price was available; raw usage is retained
and SDK-reported cost is not presented as an actual bill. Total usage for these
two comparisons is 154 requests, 567,145 input and 111,072 output tokens;
the earlier readiness run is separate.

| Level | Baseline answer match | Generalized answer match | Generalized execution |
| --- | ---: | ---: | ---: |
| l0 | 11/15 | 13/15 | 15/15 |
| l1 | 9/15 | 13/15 | 15/15 |
| l2 | 9/15 | 7/15 | 15/15 |
| l3 | 3/15 | 5/15 | 13/15 |

Paired outcomes: nine gains, three regressions, net six more matching tasks.
The previous two local response-schema exceptions did not recur. The 22
remaining mismatches are 15 row-count mismatches, five value mismatches and
two missing usable results after repair. This does not mean all JOIN or dirty
data reasoning is solved. The l2 accuracy regression must not be omitted.

This is a single development comparison, not evidence of universal improvement
across models or a new official BIRD/Spider score. The historical comparator
normalizes string case and compares row multisets, so it does not establish
ordering correctness. The combined changes were not individually ablated.
Latency increased 2.16x and input tokens 2.87x despite fewer requests; richer
context is a cost tradeoff, not a speed optimization. Separate gateway timing
effects have not been isolated. Further work should compact evidence and use
a held-out cohort rather than tuning individual measured cases.

## Validation And Evidence

- Lightweight plus new generalization tests: 37 passed.
- Full archived extraction suite: 219 passed, nine failed. All nine remaining
  failures existed before this task and concern BIRD SSE/JSON framing,
  instruction/retry/backoff behavior or repeated planning context. The shared
  decoder fixed one additional pre-existing JSON parsing test. No tests skipped.
- The default system-stage caller constructs `ExtractionEntry`, so the changes
  apply there too. This was verified in code; the complete system pipeline was
  not evaluated end to end.

Relative evidence paths in this workspace:

- `runs/extraction_baseline15_claude_20261015/`: immutable baseline records and usage.
- `runs/extraction_generalized_v1_claude_20261015/`: all candidate records, raw returns and usage ledger.
- Each run's `run_config.json`: model, cohort, entry point and source hashes.
- Candidate `measured_source.zip`: source snapshot actually used for model evaluation.
- Candidate `boundary_fix_cohort_check.json`: after evaluation, three offline
  boundary tests identified and fixed time/text expressions being interpreted as
  row caps. Requirements for all 15 measured questions are identical before and
  after that fix, verified without additional model calls. The snapshot and
  original run hashes were retained, not overwritten.
- `packages/tableflow-bench/extraction/tests/test_extraction_generalization.py`:
  offline regressions, including a public-entry test that preserves duplicate rows.

Run offline checks:

```powershell
.\scripts\check_extraction_dev.ps1
.\scripts\check_extraction_dev.ps1 -AllArchivedTests
```

For a new live comparison, use the existing launcher with a new output directory;
resuming an old run after product changes is deliberately rejected.

```powershell
.\.venv\Scripts\python.exe packages/tableflow-bench/extraction/scripts/run_extraction_baseline.py `
  --bench-root packages/tableflow-bench/extraction/data/hdrbench_baseline15 `
  --output runs/extraction_generalized_next `
  --model claude-sonnet-5 --limit 15 --levels l0,l1,l2,l3 --workers 4
```
