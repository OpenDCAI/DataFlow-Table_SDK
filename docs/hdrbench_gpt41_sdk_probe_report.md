# HDR-Bench gpt-4.1 Extraction SDK Probe Report

## Current Implementation Update

The official extraction SDK has been migrated from the previous lightweight SQL tool layer toward a core-compatible SDK path:

```text
Claude SDK main SQL agent
  -> extraction/tools/core_tools.py
  -> extraction/core/* migrated from the legacy extraction core
  -> DuckDB/native datasource execution
```

The migrated core tools expose `analyze_question`, `get_schema_context`, `rank_datasources`, `suggest_join_hints`, `validate_sql`, `execute_sql`, and `diagnose_sql_result`.

The old LangGraph workflow is not used in the official SDK path. Claude SDK remains the orchestrator; migrated core functions are callable capabilities.

Every new runner result now records `evaluation_mode`:

- `fair`: default, no column mapping or l3 registry/oracle exposure.
- `column_hint_ablation`: explicit `--use-column-mapping-hints`.
- `l3_registry_ablation`: explicit `--l3-use-registry`.
- combined ablation if both flags are enabled.

The existing optimized 25x4 numbers below remain assisted/upper-bound results because they used column hints. A new core-tools fair probe should be reported separately.

## Current Conclusion

The official extraction path now runs under:

```text
DataFlow-Table_SDK/extraction
+ Claude Agent SDK
+ local Anthropic-compatible proxy
+ old OpenAI-compatible gpt-4.1 gateway/API
```

This means the extraction SDK is evaluated as **gpt-4.1 driving Claude SDK**, not the direct OpenAI backend. The direct backend is retained only as a lightweight diagnostic baseline.

Fair SDK command shape:

```powershell
python -m extraction.bench.run_hdrbench `
  --backend claude `
  --claude-openai-proxy `
  --bench-root data\hdrbench_full150_v1 `
  --model claude-sonnet-4-5 `
  --limit 25 `
  --levels l0,l1,l2,l3 `
  --run-name gpt41_claude_proxy_fair_nostruct_top2_probe `
  --max-turns 4 `
  --l3-top-k 2 `
  --no-structured-output
```

The API base/key are supplied from the old local gateway settings when running the experiment and are not stored in this report.

## Level Definitions and Allowed Inputs

The old HDR-Bench harness defines the four levels by changing which data files are exposed. Gold files and manifest files are never passed as datasource files.

| Level | Data path | Datasource policy | Allowed to expose to agent | Not allowed in fair run |
| --- | --- | --- | --- | --- |
| `l0` | `universe_l0` | directory scan | real tables/files, table names, column names, dtypes, sample values, row counts | `gold.csv`, `gold.sql`, `manifest_l0.json` |
| `l1` | `universe_b/l1` | `manifest_dirty.json -> table_registry_by_split.l1` | registered logical tables/files, actual schema, dtypes, sample values, row counts | `column_mapping_by_split`, canonical-to-dirty mappings, gold files |
| `l2` | `universe_b/l2` | `manifest_dirty.json -> table_registry_by_split.l2` | registered logical tables/files, dirty column names, dtypes, sample values, row counts | `column_mapping_by_split`, canonical-to-dirty mappings, gold files |
| `l3` | `universe_b/l3/full` | directory scan | all full-view data files, including distractors, plus schema/sample metadata derived from those files | `table_registry_by_split.l3`, `column_mapping_by_split.l3`, `l3/oracle`, `l3/trimmed`, gold files |

Important implication: `column_mapping_by_split` is metadata for benchmark construction and analysis. It should **not** be exposed to the model in the fair l2/l3 setting, because dirty-column inference is part of the task.

The runner now keeps this distinction explicit:

- fair runs: default behavior, no column mapping hints.
- assisted/upper-bound runs: require `--use-column-mapping-hints`.
- l3 registry/oracle-style ablations: require `--l3-use-registry`.

## Baseline vs Optimized

| Run | Tasks | Exact | Cost | Total tokens | Requests | Notes |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| `gpt41_claude_proxy_probe_5x4` | 20 | 10 | $4.092054 | 2,028,078 | n/a | original Claude SDK proxy baseline |
| `gpt41_claude_proxy_coretools_fair_5x4` | 20 | 12 | $2.185388 | 1,084,948 | 104 | fair: migrated core tools, no column hints |
| `gpt41_claude_proxy_coretools_fair_25x4` | 100 | 47 | $9.954300 | 4,939,788 | 468 | fair: migrated core tools, no column hints |
| `gpt41_claude_proxy_opt_hints_top2_5x4` | 20 | 15 | $2.642928 | 1,309,914 | 128 | assisted: uses column mapping hints |
| `gpt41_claude_proxy_opt_nostruct_top2_5x4` | 20 | 15 | $1.804030 | 894,806 | 88 | assisted: mapping hints + no `StructuredOutput` |
| `gpt41_claude_proxy_opt_nostruct_top2_25x4` | 100 | 57 | $9.808574 | 4,859,182 | 472 | assisted probe, not fair final |

The core-tools fair 5x4 run improves over the original Claude SDK proxy baseline from **10/20** to **12/20** exact while reducing cost from **$4.09** to **$2.19**. The fair 25x4 run is the current official no-hint probe baseline.

The best assisted 5x4 run reduces cost by about **55.9%** versus the original 5x4 baseline while improving exact match from **10/20 to 15/20**. Because it uses column mapping hints, it should be reported as an upper-bound/diagnostic ablation, not as the official fair score.

## Fair Tool-Policy Ablation

After adding `infer_column_semantics`, stronger datasource ranking, result diagnosis, and MCP tool trimming, a fair 5x4 ablation was run. None of the new policies exceeded the existing fair 5x4 baseline, so the 25x4 gate was not opened.

| Run | Tool policy | Tasks | Exact | Cost | Notes |
| --- | --- | ---: | ---: | ---: | --- |
| `gpt41_claude_proxy_coretools_fair_5x4` | old baseline | 20 | 12 | $2.185388 | current fair 5x4 baseline |
| `gpt41_claude_proxy_fair_ranker_baseline_5x4` | baseline + new ranker prefilter | 20 | 12 | $2.380010 | no exact gain |
| `gpt41_claude_proxy_fair_semantic_5x4` | semantic | 20 | 12 | $2.384024 | l3 empty results increased |
| `gpt41_claude_proxy_fair_diagnosis_5x4` | diagnosis | 20 | 12 | $2.279488 | no exact gain |
| `gpt41_claude_proxy_fair_combined_tooltrim_5x4` | combined + MCP tool trimming | 20 | 11 | $2.304750 | failed 25x4 gate |

Decision: keep `tool_policy=baseline` as the default. The new policies remain available as explicit ablation settings, but should not be used as the official fair path until the semantic scorer and l3 datasource ranker are improved offline.

## 25x4 Core-Tools Fair Probe

Run dir:

```text
HDRBench-Exp-Results/extraction_sdk/gpt41_claude_proxy_coretools_fair_25x4
```

JSON report:

```text
docs/experiment_results/hdrbench_gpt41_claude_proxy_coretools_fair_25x4_report.json
```

Summary:

| Metric | Value |
| --- | ---: |
| tasks | 100 |
| success | 97 |
| exact_match | 47 |
| input_tokens | 4,927,334 |
| output_tokens | 12,454 |
| total_tokens | 4,939,788 |
| cost | $9.954300 |
| attempts | 114 |
| duration_seconds | 1,921.224 |

By level:

| Level | Tasks | Exact | Avg attempts | Tokens | Cost |
| --- | ---: | ---: | ---: | ---: | ---: |
| l0 | 25 | 20 | 1.00 | 1,052,099 | $2.119966 |
| l1 | 25 | 18 | 1.04 | 1,098,417 | $2.213646 |
| l2 | 25 | 8 | 1.20 | 1,150,423 | $2.321360 |
| l3 | 25 | 1 | 1.32 | 1,638,849 | $3.299328 |

Failure distribution:

| match_detail | Count |
| --- | ---: |
| exact_match | 47 |
| partial_match | 30 |
| row_count_mismatch | 15 |
| result_empty | 8 |

Interpretation:

- l0/l1 are stable under the migrated core tools.
- l2 drops mainly because fair mode no longer exposes `column_mapping_by_split`; dirty-column inference remains the main gap.
- l3 remains the bottleneck: fair datasource ambiguity and distractor handling dominate, though the run did get 1 exact match.
- Cost is now explainable and close to the previous assisted 25x4 cost, but accuracy is lower than assisted because column hints are withheld.

## 25x4 Assisted Probe

Run dir:

```text
HDRBench-Exp-Results/extraction_sdk/gpt41_claude_proxy_opt_nostruct_top2_25x4
```

Summary:

| Metric | Value |
| --- | ---: |
| tasks | 100 |
| success | 100 |
| exact_match | 57 |
| input_tokens | 4,844,147 |
| output_tokens | 15,035 |
| total_tokens | 4,859,182 |
| cost | $9.808574 |
| attempts | 139 |
| duration_seconds | 1,848.526 |

By level:

| Level | Tasks | Exact | Avg attempts | Tokens | Cost |
| --- | ---: | ---: | ---: | ---: | ---: |
| l0 | 25 | 20 | 1.16 | 1,104,558 | $2.230380 |
| l1 | 25 | 18 | 1.28 | 1,160,833 | $2.341610 |
| l2 | 25 | 19 | 1.16 | 1,123,895 | $2.269390 |
| l3 | 25 | 0 | 1.96 | 1,469,896 | $2.967194 |

Failure distribution:

| match_detail | Count |
| --- | ---: |
| exact_match | 57 |
| partial_match | 31 |
| row_count_mismatch | 9 |
| result_empty | 3 |

This 25x4 probe is useful because it isolates the value of column-level semantic hints. It should not be treated as the fair 25x4 result. A fair no-hint 25x4 probe should be rerun with the same no-structured/top-k settings and without `--use-column-mapping-hints`.

## What Changed

The effective optimizations were:

- Inline compact schema in the initial prompt, so the agent no longer has to call `get_schema_context` by default.
- Keep only `execute_sql` as the default MCP SQL tool.
- Disable Claude SDK `StructuredOutput` for the optimized run. The runtime already captures successful SQL results from `execute_sql`, so the final structured-output turn was mostly overhead.
- Add l1/l2 semantic column hints from `manifest_dirty.json` registry metadata in assisted runs only. This fixed the main l2 dirty-column failures, but it is not fair for official l2/l3 scoring.
- Compress schema/tool result payloads: 2 sample values, 3 preview rows, no default `unique`/`non_null` statistics.
- Use l3 heuristic datasource top-2 in the main fair run.
- Add proxy request instrumentation without logging full prompts or secrets.

The largest cost reduction came from disabling `StructuredOutput`: a simple l0 smoke dropped from about **61k tokens / 6 requests** to **40.6k tokens / 4 requests**.

## Token Breakdown

Current optimized 25x4 request trace:

| Metric | Value |
| --- | ---: |
| requests | 472 |
| avg_input_tokens/request | 20,526.07 |
| tool_result_requests | 272 |
| avg_system_chars | 932 |
| avg_message_text_chars | 3,622.35 |
| avg_tool_count | 28 |

The main irreducible cost is still Claude SDK/Claude Code fixed context and tool protocol overhead. Even after schema compression, each model request remains about 20k input tokens.

## L3 Finding

Fair l3 remains the main bottleneck. In the assisted 25x4 probe:

```text
l3 exact_match = 0 / 25
```

In the new migrated core-tools fair 25x4 probe:

```text
l3 exact_match = 1 / 25
```

A 5-case l3 registry/oracle ablation was also run:

| Run | Tasks | Exact | Cost | Notes |
| --- | ---: | ---: | ---: | --- |
| l3 fair top-2 | 5 | 0 | $0.784942 | directory scan + heuristic top-2 |
| l3 full scan | 5 | 0 | $0.855344 | all l3 datasource files |
| l3 registry upper bound | 5 | 2 | $0.580216 | uses manifest registry and semantic hints |

This suggests l3 failures are mainly caused by datasource/dirty-column ambiguity under the fair setting, not simply by SQL execution or model inability.

## Cost Projection

Linear projection from the core-tools fair 25x4 probe:

```text
$9.954300 / 100 * 400 = $39.82
```

Linear projection from the assisted optimized 25x4 probe:

```text
$9.808574 / 100 * 400 = $39.23
```

This is much better than the original Claude SDK proxy projection:

```text
$4.092054 / 20 * 400 = $81.84
```

The new fair core-tools projection has nearly the same cost as the assisted probe but lower exact match (**47/100** vs **57/100**). The difference is mainly the fair removal of column mapping hints, especially in l2/l3. A 400-task full run is still not recommended until l2 dirty-column inference and l3 datasource selection improve.

## Artifacts

- Main 25x4 JSON report: `docs/experiment_results/hdrbench_gpt41_claude_proxy_opt_nostruct_top2_25x4_report.json`
- Core-tools fair 25x4 JSON report: `docs/experiment_results/hdrbench_gpt41_claude_proxy_coretools_fair_25x4_report.json`
- Core-tools fair 25x4 run dir: `HDRBench-Exp-Results/extraction_sdk/gpt41_claude_proxy_coretools_fair_25x4`
- Core-tools fair 5x4 JSON report: `docs/experiment_results/hdrbench_gpt41_claude_proxy_coretools_fair_5x4_report.json`
- Core-tools fair 5x4 run dir: `HDRBench-Exp-Results/extraction_sdk/gpt41_claude_proxy_coretools_fair_5x4`
- Main 25x4 run dir: `HDRBench-Exp-Results/extraction_sdk/gpt41_claude_proxy_opt_nostruct_top2_25x4`
- Best 5x4 run dir: `HDRBench-Exp-Results/extraction_sdk/gpt41_claude_proxy_opt_nostruct_top2_5x4`
- Original baseline report: `docs/experiment_results/hdrbench_gpt41_claude_proxy_probe_5x4_report.json`

## Instrumented Fair Combined 5x4

Run dir:

```text
HDRBench-Exp-Results/extraction_sdk/gpt41_claude_proxy_fair_combined_instrumented_5x4
```

JSON report:

```text
docs/experiment_results/hdrbench_gpt41_claude_proxy_fair_combined_instrumented_5x4_report.json
```

Summary:

| Metric | Value |
| --- | ---: |
| tasks | 20 |
| success | 17 |
| exact_match | 12 |
| input_tokens | 1,108,876 |
| output_tokens | 2,745 |
| total_tokens | 1,111,621 |
| cost | $2.239712 |
| request_count | 111 |

By level:

| Level | Tasks | Exact | Success | Cost |
| --- | ---: | ---: | ---: | ---: |
| l0 | 5 | 5 | 5 | $0.416674 |
| l1 | 5 | 5 | 5 | $0.417218 |
| l2 | 5 | 2 | 4 | $0.591706 |
| l3 | 5 | 0 | 3 | $0.814114 |

Tool-call breakdown:

| Tool | Calls |
| --- | ---: |
| `execute_sql` | 21 |
| `infer_column_semantics` | 8 |
| `validate_sql` | 4 |
| `diagnose_sql_result` | 4 |

Interpretation:

- The new tools were actually called, so the lack of exact-match improvement is not caused by non-use.
- `infer_column_semantics` helped confirm some dirty output-column mappings, but current inference is too narrow: it focuses on required output columns and does not reliably infer predicate/filter columns such as bedroom count, bathroom count, or room count.
- `diagnose_sql_result` was invoked on empty-result cases, but the current diagnosis is still generic and cannot see the gold row count or gold values.
- The l3 datasource ranker now emits join/value overlap evidence, but top-k selection still does not guarantee a complete query path with both output columns and filter columns.
- This run keeps the previous 5x4 fair exact count at `12/20`; it should not trigger a 25x4 expansion yet.

## Predicate / LLM Judge Ablation

Two follow-up 5x4 runs were executed after adding `infer_query_semantics`, predicate-aware ranking/diagnosis, and optional LLM-as-judge reranking.
The deterministic predicate-combined policy was later expanded to 25x4 for a same-scale comparison with the old Core/LangGraph run.

| Run | semantic_judge_mode | Tasks | Exact | Success | Cost | Notes |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| `gpt41_claude_proxy_fair_predicate_combined_5x4` | off | 20 | 11 | 19 | $2.522156 | Predicate tool was called but did not improve l2/l3 |
| `gpt41_claude_proxy_fair_predicate_judge_5x4` | llm | 20 | 11 | 19 | $2.448988 | Judge called 8 times, no net accuracy gain |
| `gpt41_claude_proxy_fair_predicate_combined_25x4_*` | off | 100 | 44 | 95 | $12.667254 | Expanded deterministic predicate run; worse and more expensive than core-tools fair 25x4 |
| `gpt41_claude_proxy_fair_plancheck_fastpath_5x4` | off | 20 | 12 | 19 | $2.510438 | Plancheck matched 5x4 baseline accuracy but remained more expensive |

By level:

| Run | l0 | l1 | l2 | l3 |
| --- | ---: | ---: | ---: | ---: |
| predicate combined | 5/5 | 5/5 | 1/5 | 0/5 |
| predicate + judge | 5/5 | 5/5 | 1/5 | 0/5 |
| predicate combined 25x4 | 20/25 | 18/25 | 5/25 | 1/25 |

Judge usage for `gpt41_claude_proxy_fair_predicate_judge_5x4`:

| Metric | Value |
| --- | ---: |
| calls | 8 |
| applied | 8 |
| errors | 0 |
| input_tokens | 6,852 |
| output_tokens | 2,911 |
| extra_cost | $0.036992 |

Conclusion:

- Predicate semantics and LLM judge are useful for observability, but neither passed the 5x4 gate.
- The later predicate-combined 25x4 run reached **44/100** exact at **$12.667254**, below the core-tools fair 25x4 baseline of **47/100** at **$9.954300**.
- Plancheck ablations also failed the gate: `plancheck_only`, `plancheck_semantic`, `plancheck_fastpath`, and `plancheck_l3_setplanner` all stayed at **12/20** exact while costing more than the **$2.185388** fair 5x4 baseline.
- The main failure mode is not candidate generation alone. The agent still chooses wrong predicate columns or incomplete join paths, especially in apartment l2/l3 cases.
- These runs should remain ablations. The default fair baseline should not be replaced, and no 25x4/400-task expansion is recommended from these strategies.

Artifacts:

- Predicate combined JSON report: `docs/experiment_results/hdrbench_gpt41_claude_proxy_fair_predicate_combined_5x4_report.json`
- Predicate judge JSON report: `docs/experiment_results/hdrbench_gpt41_claude_proxy_fair_predicate_judge_5x4_report.json`
- Predicate combined run dir: `HDRBench-Exp-Results/extraction_sdk/gpt41_claude_proxy_fair_predicate_combined_5x4`
- Predicate judge run dir: `HDRBench-Exp-Results/extraction_sdk/gpt41_claude_proxy_fair_predicate_judge_5x4`
- Predicate combined 25x4 run dirs: `HDRBench-Exp-Results/extraction_sdk/gpt41_claude_proxy_fair_predicate_combined_25x4_l0` through `_l3`
