# Benchmarks

Reported metrics for the three DataFlow routes. Raw experiment logs and per-flag
result JSON are kept out of the repository (see `docs/archive/` locally, or
request the full reports). This file is the durable, citable summary.

## Extraction (SQL retrieval) — HDRBench

| Metric | Score |
| --- | ---: |
| Exact match (baseline tool policy) | 47/100 |

Probed on HDRBench with a GPT-4.1 Anthropic-compatible proxy. Ablations covered
tool policies (baseline / combined / predicate-aware), semantic judge, and
ranker variants.

## Processing (table transformation) — RITBench & SpreadsheetBench

Use `Offline Success` as the correctness metric. `Runtime Success` measures
whether an accepted artifact was produced (engineering stability), not benchmark
correctness.

| Route | Dataset | Runtime Success | Offline Success |
| --- | --- | ---: | ---: |
| Multi-agent SDK route | RITBench90 | 75/90 = 83.33% | 71/90 = 78.89% |
| Multi-agent SDK route | SpreadsheetBench400 | 356/400 = 89.00% | 337/400 = 84.25% |
| Claude Code CLI baseline | RITBench90 | 28/90 = 31.11% | 22/90 = 24.44% |
| Claude Code CLI baseline | SpreadsheetBench400 | 358/400 = 89.50% | 161/400 = 40.25% |
| AutoGen baseline | RITBench90 | 6/90 = 6.67% | 4/90 = 4.44% |
| AutoGen baseline | SpreadsheetBench400 | 313/400 = 78.25% | 163/400 = 40.75% |

Additional OOD-style real-table smoke:

| Evaluation set | Runtime Success | Offline Exact |
| --- | ---: | ---: |
| 10 self-built public real-table tasks | 10/10 = 100.00% | 6/10 = 60.00% |

## Analysis (heterogeneous insight) — DataCrossBench

| Metric | Score |
| --- | ---: |
| Overall score | 0.6991 |

## Trust boundary

- Runtimes do not read benchmark gold answers or evaluator feedback.
- Gold/evaluator output is used only after finalization for offline reporting.
- Private API keys are supplied through environment variables, never committed.
