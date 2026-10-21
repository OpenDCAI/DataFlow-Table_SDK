# Extraction current-product baseline

Date: 2026-10-15. This measures the restored public product entry point before
any extraction algorithm or prompt optimization.

## Configuration

- Entry: `tableflow.extraction.ExtractionEntry.extract`.
- Baseline: `4188f1fa363fa3dfd8a6365337a1c4e8588a227a`; product sources unchanged during this run.
- Pipeline: default Hybrid fast SQL generation plus conditional evidence-driven Repair v2.
- Model: `claude-sonnet-5` for both phases, through the existing Zcloud account.
  All 80 provider responses reported this model. The saved BIRD default still
  named GPT, but the current model-list endpoint advertised Claude models.
- Data: 15 original HDRBench variant-A case IDs selected using random seed
  `20261015`, each at l0/l1/l2/l3; 60 tasks, four independent worker processes.
  Selection used public case IDs, not gold answers or previous model outcomes.
- Product defaults retained: max_turns 7; Repair v2 internally uses four SDK turns;
  fast generation has its existing 1,200-token response cap. No new 300-second
  task cutoff, 20-step harness, grace period, or prompt restriction was added.
- Gold CSV/SQL is read by the external scorer after extraction, never passed to
  `ExtractionEntry`. No agent has filesystem tools in this product path.
- Comparator: the restored historical HDRBench row-multiset comparator, with its
  existing case-insensitive string normalization. This is a development baseline,
  not official BIRD/Spider accuracy or a finalized paper scoring specification.

## Results

| Level | Answer match | Successful execution | Mean latency |
| --- | ---: | ---: | ---: |
| l0 | 11/15 (73.3%) | 15/15 | 7.78 s |
| l1 | 9/15 (60.0%) | 15/15 | 7.44 s |
| l2 | 9/15 (60.0%) | 13/15 | 11.01 s |
| l3 | 3/15 (20.0%) | 12/15 | 24.07 s |
| Total | 32/60 (53.3%) | 55/60 (91.7%) | 12.58 s |

P50 latency: 7.58 s. P90: 20.14 s.
Provider request window: approximately 194.4 s with four
workers; per-task latency includes the actual extraction and conditional repair.

| Path | Tasks | Successful execution | Answer match |
| --- | ---: | ---: | ---: |
| Fast path, no repair | 44 | 44 | 28 |
| Repair triggered | 14 | 11 | 4 |
| Unhandled local response-schema exception | 2 | 0 returned | 0 |

The gap is mainly between executable SQL and correct results. Only 3/15 l3
answers matched. Two tasks also exposed a definite local robustness bug.

## Error Findings

Of the 28 non-matching tasks, 16 had a row-count mismatch, seven returned the
wrong values with the expected row count, three returned no usable result,
and two raised a local exception.

1. Unrequested DISTINCT removes meaningful duplicates. For example,
   `spider__apartment_rentals__01238/l0` returned two facility codes while gold
   contains three rows, including a repeated Gym. The returned SQL uses DISTINCT.
2. Dirty-schema column and JOIN selection is unreliable. For example,
   `spider__sports_competition__03356/l2` joined a club key to a player ID,
   returning six rows rather than the correct 15. Successful execution did not
   trigger a semantic correction.
3. `OpenAISQLAgent._generation_plan` directly calls
   `dict(payload['column_bindings'])`. A list of strings raises ValueError and
   bypasses the normal repair path. Actual tracebacks identify this exact line
   for `cre_Theme_park__05916/l2` and `entrepreneur__02274/l2`.
4. Repair is available but is not sufficient validation of correctness. Four of
   14 escalated tasks matched; 11 executed successfully. One failed task reached
   the product's existing four-turn Repair limit; two others failed SQL repair.

No model or product fixes were applied after seeing these failures. The next
comparison should use the same case IDs, model, scorer, and configuration.

## Which Earlier Improvements Are Active?

| Earlier work | Present in restored code | Used by default ExtractionEntry |
| --- | --- | --- |
| Hybrid fast path, schema/sample evidence, conditional Repair v2, candidate submission | Yes | Yes |
| Shared semantic_context and SQL-dialect support added with the BIRD work | Yes | Yes when the caller supplies the relevant context/datasources |
| BIRD stateful external-feedback repair and interactive semantic contract | Yes, in InteractiveSQLAgent and the BIRD adapter | No; the public default selects HybridSQLAgent |
| Spider-DBT project editing, automatic artifact submission, 20-step harness and CLI bridges | Yes, in the benchmark package | No; these operate on a DBT project rather than the public SQL extraction entry |

This was verified from both the call graph and commit history. Commit
`9647b68` added evidence-driven hybrid repair; `4e3646f` added BIRD and
shared semantic/dialect support. Later benchmark changes cannot all be assumed
to run in the product simply because their code is in the same repository.

The current remote main branch was also fetched and inspected at
`e19cc0e58201e4fbb73f2b86d1a1dd079c721ba9`. Its ExtractionEntry, HybridSQLAgent,
OpenAISQLAgent, ClaudeRepairAgent, configuration, and InteractiveSQLAgent files
are identical to this baseline. Differences in five extraction helper files
remove old native SQL-planning/export routines and unused definitions/imports;
those removed symbols are not called by the tested public extraction path.
This was a source comparison, not a second model evaluation of main.

## Usage And Audit

Main 60-task baseline: 80 upstream requests, zero HTTP/transport errors,
zero missing usage responses, 146,615 input tokens (including 39,371 cached input),
and 53,550 output tokens. Cached tokens are a subset of input and must not be
added again.

A verified current gateway price table was unavailable, so estimated USD cost
is explicitly unknown, not zero. The SDK's own cost fields are retained as raw
output but are not treated as a reconciled gateway bill.

The separate 12-task readiness run used 14 requests, 20,663 input tokens and
7,998 output tokens. This includes the one rerun needed after a missing local
proxy startup was fixed in the new launcher; that infrastructure attempt remains
in its append-only raw records. Main baseline plus readiness: 94 requests,
167,278 input and 61,548 output tokens. The main 60-task baseline did not reuse
or select the best readiness answers.

Evidence paths, relative to this workspace:

- `runs/extraction_baseline15_claude_20261015/run_config.json`: source hashes, configuration and the fixed task list.
- `runs/extraction_baseline15_claude_20261015/records.jsonl`: all 60 per-task outcomes and failure tracebacks.
- `runs/extraction_baseline15_claude_20261015/summary.json`: machine-readable aggregate.
- `runs/extraction_baseline15_claude_20261015/product-results/`: raw product return values.
- `runs/extraction_baseline15_claude_20261015/usage-ledger/`: every upstream attempt, duration, request ID and original usage.
- `packages/tableflow-bench/extraction/data/hdrbench_baseline15/_smoke_manifest.json`: original data source, selected case IDs, seed and copied byte count.

Reproduction (a new output directory is required after changing the product):

```powershell
.\.venv\Scripts\python.exe packages/tableflow-bench/extraction/scripts/run_extraction_baseline.py `
  --bench-root packages/tableflow-bench/extraction/data/hdrbench_baseline15 `
  --output runs/extraction_baseline15_claude_20261015 `
  --model claude-sonnet-5 --limit 15 --levels l0,l1,l2,l3 --workers 4
```

The launcher reuses existing process-level BIRD_API_BASE/BIRD_API_KEY credentials
without printing or persisting them. Resuming an unchanged run skips completed
tasks. It rejects resume when the model or recorded product source hashes change.
