# DataFlow-Table Analysis / Visualization Evaluation Report

Date: 2026-08-16
Repository baseline: `9d78b08`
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
  contributes zero to these aggregate metrics; therefore VisEval contract
  metrics use all 300 sampled tasks, while `Completed/Failed` is shown
  separately.
- **VisEval semantic score** is the equal-weight mean of chart-type, X-field,
  and Y-field matches against the released `chart` and `vis_obj` fields.
  `horizontal_bar`/`bar`, `area`/`line`, and `donut`/`pie` are canonicalized;
  a missing Y is correct when the gold measure is a derived `COUNT(...)`.
  This is an additional transparent diagnostic, not a replacement for the
  released VisEval contract score.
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

The first local smoke/formal attempt used the task's first arbitrary CSV and
missed VisEval's `nl_queries` field. Those provisional contract-only numbers
are not comparable and are intentionally superseded below. The corrected
runner materializes each task's `vis_query.data_part.sql_part` into
`query_result.csv`, places it first in the agent input, and only then exposes
referenced source tables. The sample remains stratified at 150 single-table and
150 multiple-table tasks.

| Agent | Tasks | Completed | Failed | Validity | Legality | Readability | Vis AVG |
|---|---:|---:|---:|---:|---:|---:|---:|
| Our SDK | 300 | 294 | 6 | 98.00% | 98.00% | 98.00% | 98.00% |
| Claude Code | 300 | 294 | 6 | 98.00% | 98.00% | 98.00% | 98.00% |
| Codex | 300 | 294 | 6 | 98.00% | 98.00% | 98.00% | 98.00% |

| Agent | Semantic AVG | Chart type | X field | Y field |
|---|---:|---:|---:|---:|
| Our SDK | 84.47% | 76.53% | 82.31% | 94.56% |
| Claude Code | 76.42% | 55.78% | 80.61% | 92.86% |
| Codex | 77.89% | 60.88% | 80.27% | 92.52% |

| Agent | Mean ms | P50 ms | P95 ms | Input tokens | Output tokens | Cost |
|---|---:|---:|---:|---:|---:|---:|
| Our SDK | 13,176 | 12,707 | 18,632 | 1,761,453 | 1,132,390 | $20.2647 |
| Claude Code | 19,264 | 17,297 | 30,781 | 201,756 | 554,972 | $11.4174 |
| Codex | 18,445 | 18,325 | 21,715 | 0* | 296,616* | $4.4492 |

## Failure accounting

- Analysis completed all Claude DABench retries and all 100 T2R tasks for
  every agent. Codex has one DABench timeout/exception.
- Visualization failures are retained as explicit rows. All three agents fail
  on the same six tasks after correction: tasks `1307@y_name@DESC` and `1309`
  contain invalid `SUM(COUNT(*))`; task `158` has an ambiguous `year`; task
  `2051@x_name@ASC` references an invalid `EXCEPT` alias; task `4020` points to
  tables absent from its declared `customer_deliveries` database; and task
  `676` has a missing `GROUP BY` conjunction. These are released benchmark
  data/query inconsistencies, not agent or renderer failures, and are retained
  rather than patched with task-specific aliases.
- The corrected materializer also handles VisEval databases whose bundled
  `.sqlite` file is empty by loading the referenced CSV tables into an isolated
  in-memory SQLite database. It never passes arbitrary SQL/data strings to path
  resolution.
- The Analysis runner now scopes T2R task IDs by language (`zh-0`, `en-0`,
  etc.), preventing resume collisions between the two language partitions.
  The Visualization sampler now handles a one-item smoke sample and retains
  the required single/multiple split metadata.

## Code and core changes

The evaluation code lives under `packages/tableflow-bench` and includes
standalone runners, preflight checks, scorers, materialization, tests, and the
report. The generic core visualization changes are:

- explicit chart types now take precedence over automatic temporal inference;
- numeric identifiers are excluded from date detection;
- histogram/count charts represent derived counts without inventing a physical
  `count` column;
- LLM plans are normalized to valid channel roles and may declare
  `aggregate=count`;
- rendering can try deterministic fallback plans after an invalid or
  non-plottable proposal.

These changes are backwards-compatible and are covered by focused tests. No
benchmark gold answers, evaluators, or task-specific constraints were added to
`src/tableflow/analysis` or `src/tableflow/visualization`.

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
