# Accuracy Comparison

This document records the current reported comparison for the multi-agent Claude
Agent SDK processing route. The key number for benchmark correctness is
`Offline Success`. `Runtime Success` is reported separately because it measures
artifact generation and runtime acceptance, not exact benchmark correctness.

## Metric Definitions

| Metric | Meaning |
| --- | --- |
| Runtime Success | The route produced an accepted output artifact under the runtime protocol. |
| Offline Success | The finalized artifact passed the benchmark scorer after runtime finished. |
| Online + Offline Replay | A verified replay path recovered from public inputs and stored scripts/lessons. |
| Route Union / Accepted Artifacts | Union over accepted artifacts from already-run routes, used to estimate current upper-bound capability. |

Benchmark evaluators and gold answers are not used inside runtime generation or
repair. They are used only for offline reporting.

## Reproduction Boundary

The single-task SDK runtime is packaged in this branch and can run standalone.
Full benchmark offline scoring requires the corresponding benchmark datasets
and evaluator code. When those external scorer paths are unavailable, this
branch can still generate artifacts and trajectories, but it cannot reproduce
the official offline scores by itself.

## Main Benchmark Comparison

| Route | Dataset / Slice | Runtime Success | Offline Success | Notes |
| --- | --- | ---: | ---: | --- |
| Multi-agent Claude SDK route | RITBench90 | 75/90 = 83.33% | 71/90 = 78.89% | Strongest current SDK route with replay/finalization support. |
| Multi-agent Claude SDK route | SpreadsheetBench400 | 356/400 = 89.00% | 337/400 = 84.25% | Route-union / accepted-artifact result; offline exact remains lower. |
| Claude Code CLI baseline | RITBench90 | 28/90 = 31.11% | 22/90 = 24.44% | General coding agent baseline. |
| Claude Code CLI baseline | SpreadsheetBench400 | 358/400 = 89.50% | 161/400 = 40.25% | High artifact completion but much lower exact benchmark success. |
| AutoGen baseline | RITBench90 | 6/90 = 6.67% | 4/90 = 4.44% | General multi-agent framework baseline. |
| AutoGen baseline | SpreadsheetBench400 | 313/400 = 78.25% | 163/400 = 40.75% | High execution rate, low exact success. |

## OOD-Style Real Table Smoke

The route was also checked on 10 self-built public real-table tasks based on
Vega Datasets and seaborn-data style tables. These tasks cover projection,
filtering, joining, groupby aggregation, sorting/top-k, numeric transformation,
category mapping, and missing-value handling.

| Evaluation Set | Runtime Success | Offline Exact Success | Passed Tasks | Failed Tasks |
| --- | ---: | ---: | --- | --- |
| 10 self-built real-table tasks | 10/10 = 100.00% | 6/10 = 60.00% | T001, T002, T004, T005, T007, T008 | T003, T006, T009, T010 |

Main failure types on the OOD-style tasks:

| Task | Main Issue | Note |
| --- | --- | --- |
| T003 cars | Rounding precision | Output structure was mostly correct; numeric precision differed from evaluator expectation. |
| T006 movies | Aggregation/filter semantics | Schema was correct, but grouped counts/aggregate values deviated. |
| T009 gapminder | Category/order interpretation | Income-band order differed from exact evaluator ordering. |
| T010 flights | Category assignment / exact order | Most logic was correct, but category and ordering details differed. |

## Interpretation

The multi-agent SDK route outperforms direct general-purpose agent baselines on
offline exact success. The strongest gains come from route-specific components:

- public table/workbook profiling
- specialist subagents
- public MCP tools
- fixed sandbox execution
- code hygiene and artifact finalizers
- lesson replay and preservation gates

The remaining work is to move replay and route-union capability into stable
online behavior without degrading already correct samples.

## Reading The Table Correctly

- Prefer `Offline Success` when comparing benchmark accuracy.
- Use `Runtime Success` to understand execution stability and artifact
  production.
- A route can have high runtime success and low offline success if it writes a
  file that is syntactically valid but semantically wrong.
- A lower runtime success can still be useful if the produced artifacts are more
  exact on benchmark scoring.
