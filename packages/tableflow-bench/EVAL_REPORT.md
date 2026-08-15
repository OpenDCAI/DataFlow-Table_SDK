# DataFlow-Table Analysis / Visualization Evaluation Report

Date: 2026-08-15
Repository baseline: `f9b52a26abba05b38cb9e297a6985891a1f42667`
Evaluation branch: `eval/analysis-visualization-20260814`

## Scope and setup

The runners exercise the Analysis and Visualization modules independently.
They do not execute the extraction -> processing -> analysis -> visualization
pipeline. Every agent used the same `claude-sonnet-5` model, the same pinned
benchmark archives, headless execution, seed `20260813`, and concurrency `2`.

| Dataset | Pinned revision | Local records | Evaluated sample |
|---|---|---:|---:|
| DABench | `b455d578e30fee513abd79936cbdf7a6de026cb5` | 257 | all 257 |
| T2RBench | `c68eff25ed64b91e17ed7a8aed8be88f3adc1562` | 386 (261 zh / 125 en) | 100 (50 zh / 50 en) |
| VisEval | `e31f904bce65b029d2b5fa0edb3be786a73a5452` | 1,150 (688 single / 462 multiple) | 300 (150 single / 150 multiple) |

The benchmark archives and run outputs are ignored local artifacts; no dataset
or result JSONL is included in Git.

The measured CLI versions were Claude Code `2.1.233` and Codex package
`@openai/codex 0.147.0` (the local wrapper reports `10.147.0.2`).

## Metric definitions

- **DABench Accuracy** is numeric exact match against the released
  `common_answers` label, with numeric formatting normalized and `1e-6`
  absolute/relative tolerance. The denominator is completed tasks; failures
  are reported separately.
- **T2RBench NAC / ICC / GEC** are the reproducible local proxies implemented
  in `analysis/src/analysis/scorer.py`: numeric key-point recall, key-point
  token recall, and an equal-weight report-quality proxy. `AVG` is their
  arithmetic mean. The release does not include the paper's external coder,
  BERTScore, or GEC judge services, so these are not official paper scores.
- **VisEval Validity / Legality / Readability** are deterministic artifact
  contracts in `visualization/src/visualization/scorer.py`. A failed task
  contributes zero to these aggregate metrics; therefore VisEval metrics use
  all 300 sampled tasks, while `Completed/Failed` is shown separately.
- **Efficiency** is per-task wall-clock latency in milliseconds. Analysis
  percentiles use completed tasks; Visualization percentiles use all rows,
  matching the runner's aggregate implementation. We report mean, p50, and
  p95.
- **API cost** is
  `(input_tokens * input_rate + output_tokens * output_rate + cache_read_tokens * cache_read_rate + cache_write_tokens * cache_write_rate) / 1,000,000`.
  Default Sonnet rates are input `$3/M`, output `$15/M`, cache read `$0.30/M`,
  and cache write `$3.75/M`; `TABLE_PRICE_JSON` overrides them and an explicit
  gateway cost field wins. Codex exposes only aggregate token text in this
  run, so its charge is conservatively assigned to output tokens.

## Analysis results

### Accuracy and report quality

| Benchmark | Agent | Tasks | Completed | Failed | Accuracy | NAC | ICC | GEC | T2R AVG |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| DABench | Our SDK | 257 | 257 | 0 | 24.90% | - | - | - | - |
| DABench | Claude Code | 257 | 257 | 0 | 23.74% | - | - | - | - |
| DABench | Codex | 257 | 256 | 1 | 14.84% | - | - | - | - |
| T2RBench | Our SDK | 100 | 100 | 0 | - | 44.06% | 60.27% | 67.41% | 57.25% |
| T2RBench | Claude Code | 100 | 100 | 0 | - | 41.72% | 63.42% | 69.57% | 58.24% |
| T2RBench | Codex | 100 | 100 | 0 | - | 38.44% | 70.87% | 71.43% | 60.25% |

### Efficiency and cost

| Benchmark | Agent | Mean ms | P50 ms | P95 ms | Input tokens | Output tokens | Cost |
|---|---|---:|---:|---:|---:|---:|---:|
| DABench | Our SDK | 109,346 | 95,703 | 205,458 | 934,924 | 2,911,754 | $48.8853 |
| DABench | Claude Code | 191,739 | 184,466 | 342,163 | 24,136,916 | 41,101,148 | $759.6418 |
| DABench | Codex | 29,079 | 28,790 | 37,397 | 0* | 995,705* | $14.9356 |
| T2RBench | Our SDK | 142,707 | 130,136 | 286,901 | 446,199 | 1,441,225 | $24.1043 |
| T2RBench | Claude Code | 221,355 | 214,701 | 501,780 | 4,383,943 | 8,005,968 | $146.7264 |
| T2RBench | Codex | 60,920 | 54,173 | 108,554 | 0* | 479,532* | $7.1930 |

`*` Codex aggregate-token fallback.

## Visualization results

| Agent | Tasks | Completed | Failed | Validity | Legality | Readability | Vis AVG |
|---|---:|---:|---:|---:|---:|---:|---:|
| Our SDK | 300 | 240 | 60 | 80.00% | 71.33% | 80.00% | 77.11% |
| Claude Code | 300 | 249 | 51 | 83.00% | 80.67% | 83.00% | 82.22% |
| Codex | 300 | 247 | 53 | 82.33% | 80.33% | 82.33% | 81.67% |

| Agent | Mean ms | P50 ms | P95 ms | Input tokens | Output tokens | Cost |
|---|---:|---:|---:|---:|---:|---:|
| Our SDK | 19,673 | 20,139 | 32,045 | 1,470,468 | 976,831 | $17.3834 |
| Claude Code | 27,215 | 27,857 | 44,715 | 358,361 | 832,048 | $17.8531 |
| Codex | 20,017 | 21,927 | 28,387 | 0* | 409,296* | $6.1394 |

## Failure accounting

- Analysis completed all Claude DABench retries and all 100 T2R tasks for
  every agent. Codex has one DABench timeout/exception.
- Visualization failures are retained as explicit rows. Across the three
  agents, the recurring classes are unsupported `.sqlite` preview inputs,
  duplicate-key dataframe assembly, non-plottable requested column pairs, and
  long generated values being passed as filesystem names. These are task-level
  failures; no source-module workaround was added for benchmark-only data
  problems.
- The Analysis runner now scopes T2R task IDs by language (`zh-0`, `en-0`,
  etc.), preventing resume collisions between the two language partitions.
  The Visualization sampler now handles a one-item smoke sample and retains
  the required single/multiple split metadata.

## Code and core changes

The evaluation code lives under `packages/tableflow-bench` and includes
standalone runners, preflight checks, scorers, tests, and the report. The only
core `src` change is the backwards-compatible optional usage metadata returned
by `plan_chart_with_llm(..., return_metadata=True)`, used to account for Our
Visualization API cost. No benchmark gold answers, evaluators, or task
constraints were added to `src/tableflow/analysis` or
`src/tableflow/visualization`.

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

The standalone runners also accept `--resume`; benchmark data is never uploaded
by the runner. Required environment variable names are `TABLE_API_URL` and
`TABLE_API_KEY`; `TABLE_MODEL` is optional and defaults to the configured
model.
