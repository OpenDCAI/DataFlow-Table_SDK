# Extraction Optimization Log

This document tracks extraction SDK implementation and optimization pushes.

## 2026-06-21 Push 1: Core-Compatible Claude SDK Baseline

### Scope

- Added the official `extraction/` package in `DataFlow-Table_SDK`.
- Positioned extraction as a Claude SDK upgrade of the legacy extraction core, not a standalone rewrite.
- Migrated non-LangGraph legacy core utilities into `extraction/core/`.
- Exposed migrated core capabilities as Claude SDK MCP tools through `extraction/tools/core_tools.py`.
- Updated the Claude SDK SQL agent to use core tools by default.
- Kept the direct OpenAI backend as a diagnostic baseline only.
- Added HDR-Bench runner, Anthropic-compatible OpenAI proxy, and cost report utilities.
- Added documentation for architecture, fair/assisted boundaries, migration mapping, and probe results.

### Architecture

Current official path:

```text
Claude SDK main SQL agent
  -> extraction/tools/core_tools.py
  -> extraction/core/*
  -> DuckDB/native datasource execution
  -> HDR-Bench runner and cost instrumentation
```

The old LangGraph workflow is not used in the SDK main path. Claude SDK remains the orchestrator.

### Fairness Boundary

Default evaluation mode is `fair`.

Fair runs do not expose:

- `gold.sql`
- `gold.csv`
- `column_mapping_by_split`
- l3 registry/oracle/trimmed datasource information

Assisted/upper-bound modes require explicit flags:

- `--use-column-mapping-hints`
- `--l3-use-registry`

The runner writes `evaluation_mode` to both row-level results and summary metadata.

### Main Results

| Run | Mode | Tasks | Exact | Success | Cost | Notes |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| `gpt41_claude_proxy_coretools_fair_5x4` | fair | 20 | 12 | 20 | $2.185388 | migrated core tools baseline |
| `gpt41_claude_proxy_coretools_fair_25x4` | fair | 100 | 47 | 97 | $9.954300 | current official no-hint probe |
| `gpt41_claude_proxy_opt_nostruct_top2_25x4` | assisted | 100 | 57 | 100 | $9.808574 | uses column hints; upper bound only |

Core-tools fair 25x4 by level:

| Level | Tasks | Exact | Cost | Main issue |
| --- | ---: | ---: | ---: | --- |
| l0 | 25 | 20 | $2.119966 | mostly stable |
| l1 | 25 | 18 | $2.213646 | mostly stable |
| l2 | 25 | 8 | $2.321360 | dirty-column inference without mapping hints |
| l3 | 25 | 1 | $3.299328 | datasource ambiguity, distractors, dirty columns |

400-task linear projection from the current fair 25x4 run:

```text
$9.954300 / 100 * 400 = $39.82
```

### Validation

- `python -m compileall extraction`
- `rg -n "tableflows\." extraction` returned no matches.
- Local non-LLM smoke: migrated core loaded HDR-Bench datasource files and executed gold SQL successfully.
- Claude SDK + proxy + gpt-4.1 smoke: l0 `spider__aircraft__04821` exact match, token/cost fields valid.

### Known Issues / Next Optimization Targets

- l2 accuracy drops sharply in fair mode because dirty-column semantic mapping is not exposed.
- l3 remains the main bottleneck because fair full-view datasource selection includes distractors.
- Each Claude SDK task still has about four model requests in common cases; fixed Claude SDK/tool protocol context keeps input tokens around 20k per request.
- Next work should focus on fair dirty-column inference, l3 datasource ranking, and reducing unnecessary SDK turns without reintroducing oracle metadata.

