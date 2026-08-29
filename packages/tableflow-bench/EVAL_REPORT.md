# DataFlow-Table Analysis / Visualization Evaluation Report

Date: 2026-08-15
Repository baseline: `f9b52a26abba05b38cb9e297a6985891a1f42667`
Evaluation branch: `eval/analysis-visualization-20260814`

## Scope and Status

The runners call the Analysis and Visualization entry points independently.
They do not execute the extraction -> processing -> analysis -> visualization
pipeline. The primary matrix is Our SDK, Claude Code, and Codex with the same
`claude-sonnet-5` model and headless execution.

The local benchmark archives pass the pinned-count preflight:

| Dataset | Pinned revision | Local records | Sampling |
|---|---|---:|---|
| DABench | `b455d578e30fee513abd79936cbdf7a6de026cb5` | 257 | all 257 |
| T2RBench | `c68eff25ed64b91e17ed7a8aed8be88f3adc1562` | 386 | 100, fixed 50 zh / 50 en |
| VisEval | `e31f904bce65b029d2b5fa0edb3be786a73a5452` | 1,150 (688 single / 462 multiple) | fixed 300, intended 150 / 150 |

The report below records the completed `runs/formal-20260815-r4` run. That
run was started before two runner fixes landed: the VisEval merged-file
sampler did not retain the single/multiple partition, and NUL bytes in some
T2R table previews reached `subprocess`. Therefore the existing VisEval
numbers are **provisional and must not be treated as the final stratified
sample result**. The analysis runner now supports `--resume` to retry the
known failed rows after exporting the API variables.

## Metric Definitions

- **DABench Accuracy**: numeric exact match against the released
  `common_answers` label, with numeric formatting normalized and `1e-6`
  absolute/relative tolerance. The denominator is completed tasks; failures
  are reported separately.
- **T2RBench NAC / ICC / GEC**: the release contains reference key points but
  not the paper's external coder/BERTScore/GEC judge services. The local,
  deterministic proxy is documented in
  `analysis/src/analysis/scorer.py`: numeric key-point recall (NAC), key-point
  token recall (ICC), and an equal-weight report-quality proxy (GEC). `AVG` is
  the arithmetic mean of the three. These scores are not directly comparable
  with the paper's official judge scores.
- **VisEval Validity / Legality / Readability**: deterministic artifact
  contracts in `visualization/src/visualization/scorer.py`. Validity requires
  a non-empty JSON artifact plus PNG/ECharts output; legality checks the chart
  type and referenced columns; readability checks title and image/ECharts
  dimensions/structure. `Vis AVG` is their arithmetic mean. This is a
  contract-level score, not semantic pixel judgment.
- **Efficiency**: per-task wall-clock latency in milliseconds; report mean,
  p50, and p95. Percentiles are computed over completed tasks.
- **API cost**: `(input_tokens * input_rate + output_tokens * output_rate +
  cache_read_tokens * cache_read_rate + cache_write_tokens *
  cache_write_rate) / 1,000,000`. The default Sonnet rates in the runner are
  input `$3/M`, output `$15/M`, cache read `$0.30/M`, and cache write `$3.75/M`;
  `TABLE_PRICE_JSON` overrides them and an explicit gateway cost field wins.
  Codex's CLI exposes only aggregate token text in this run, so its charge is
  conservatively assigned to output tokens. Our Visualization planner did not
  expose usage in this pre-fix run and is recorded as `$0` only in the raw
  legacy summary; the new optional telemetry path prevents that omission in
  subsequent runs.

## Completed Analysis Results (r4)

Scores are percentages. `Accuracy` is DABench exact match; `T2R AVG` is the
T2RBench proxy average.

| Benchmark | Agent | Tasks | Completed | Failed | Accuracy | NAC | ICC | GEC | T2R AVG |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| DABench | Our SDK | 257 | 257 | 0 | 24.90% | - | - | - | - |
| DABench | Claude Code | 257 | 232 | 25 | 22.84% | - | - | - | - |
| DABench | Codex | 257 | 256 | 1 | 14.84% | - | - | - | - |
| T2RBench | Our SDK | 100 | 100 | 0 | - | 44.06% | 60.27% | 67.41% | 57.25% |
| T2RBench | Claude Code | 100 | 67 | 33 | - | 47.11% | 65.23% | 72.53% | 61.62% |
| T2RBench | Codex | 100 | 67 | 33 | - | 34.25% | 64.87% | 69.17% | 56.10% |

## Provisional Visualization Results (r4)

These rows used the pre-fix deterministic sample, not the required 150/150
single/multiple split, and must be rerun before publication.

| Agent | Tasks | Completed | Failed | Validity | Legality | Readability | Vis AVG |
|---|---:|---:|---:|---:|---:|---:|---:|
| Our SDK | 300 | 245 | 55 | 81.67% | 74.00% | 81.67% | 79.11% |
| Claude Code | 300 | 248 | 52 | 82.67% | 81.00% | 82.67% | 82.11% |
| Codex | 300 | 252 | 48 | 84.00% | 82.00% | 84.00% | 83.33% |

## Efficiency and Cost (r4)

| Benchmark | Agent | Mean ms | P50 ms | P95 ms | Input tokens | Output tokens | Cost |
|---|---|---:|---:|---:|---:|---:|---:|
| DABench | Our SDK | 109,346 | 95,703 | 205,458 | 934,924 | 2,911,754 | $48.8853 |
| DABench | Claude Code | 193,209 | 186,884 | 343,938 | 22,025,120 | 37,519,264 | $692.9206 |
| DABench | Codex | 29,079 | 28,790 | 37,397 | 0* | 995,705* | $14.9356 |
| T2RBench | Our SDK | 142,707 | 130,136 | 286,901 | 446,199 | 1,441,225 | $24.1043 |
| T2RBench | Claude Code | 194,669 | 177,455 | 498,549 | 2,805,609 | 5,171,242 | $94.7670 |
| T2RBench | Codex | 56,328 | 51,578 | 88,504 | 0* | 291,852* | $4.3778 |
| VisEval (provisional) | Our SDK | 21,710 | 21,497 | 35,241 | 0 | 0 | $0.0000** |
| VisEval (provisional) | Claude Code | 27,980 | 28,250 | 47,002 | 403,128 | 905,995 | $19.2388 |
| VisEval (provisional) | Codex | 22,213 | 23,124 | 32,342 | 0* | 419,618* | $6.2943 |

`*` Codex aggregate-token fallback. `**` legacy Our Visualization summary
before the new usage telemetry path; not a valid indication of zero API use.

## Failure Accounting and Follow-up

The 25 Claude DABench failures were `claude not found` races during a CLI
installation. The 33 Claude and 33 Codex T2R failures were `embedded null
byte` prompt construction failures. One Codex DABench task timed out. The
runner now strips NULs before invoking a CLI and accepts `--resume`, so the
retry command should target the existing Analysis output directory and only
replace failed rows. Visualization should be run in a new output directory
after the sampler fix, because its 300-task sample changed.

No benchmark datasets are tracked by Git. No benchmark-specific gold-answer,
evaluator, or task constraint code remains under `src/tableflow/analysis` or
`src/tableflow/visualization`; the only core change is the optional,
backwards-compatible usage metadata returned by
`plan_chart_with_llm(..., return_metadata=True)` for cost accounting.

## Reproduction

```bash
export TABLE_API_URL="https://<gateway>"
export TABLE_API_KEY="<key>"
export TABLE_MODEL="claude-sonnet-5"

python packages/tableflow-bench/scripts/run_matrix.py \
  --skip-download \
  --data-root packages/tableflow-bench \
  --output-root runs/formal-final \
  --concurrency 2
```

For retries against the existing r4 Analysis results, add `--resume` to each
Analysis runner invocation. The updated CLI versions are Claude Code
`2.1.233` and `@openai/codex` `0.147.0` (the local wrapper reports
`10.147.0.2`).
