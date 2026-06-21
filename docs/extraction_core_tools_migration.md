# Extraction Core Tools Migration

## Positioning

The official `extraction/` package is now treated as a Claude SDK upgrade of the legacy extraction core, not a separate lightweight rewrite.

The intended architecture is:

```text
Claude SDK main SQL agent
  -> migrated core tools exposed as MCP tools
  -> legacy datasource loading / schema / validation / execution utilities
  -> HDR-Bench runner and cost instrumentation
```

Claude SDK is still the only orchestrator in the official SDK path. The old LangGraph workflow is not migrated into the main path.

## Migrated Modules

| Legacy module | New module | Purpose |
| --- | --- | --- |
| `tableflows/extraction/native_engine.py` | `extraction/core/native_engine.py` | Load CSV, Parquet and SQLite datasources; register tables in DuckDB; execute SQL; infer joins and schema text. |
| `tableflows/extraction/sqlbot_core/schema.py` | `extraction/core/schema.py` | Build schema context from datasource specs. |
| `tableflows/extraction/sqlbot_core/tooling.py` | `extraction/core/tooling.py` | Build execution payloads around native SQL execution. |
| `tableflows/extraction/sqlbot_core/validation.py` | `extraction/core/validation.py` | Read-only SQL validation and lightweight non-fatal warnings. |
| `tableflows/extraction/sqlbot_core/error_utils.py` | `extraction/core/error_utils.py` | Classify SQL/runtime errors for repair. |
| `tableflows/extraction/sqlbot_core/planning.py` | `extraction/core/planning.py` | Detect join, aggregation, ordering, distinct and limit needs. |
| `tableflows/extraction/sqlbot_core/retrieval.py` | `extraction/core/retrieval.py` | Build retrieval context and examples from schema/question signals. |
| `tableflows/extraction/sqlbot_core/routing.py` | `extraction/core/routing.py` | Choose a lightweight route/complexity class. |
| `tableflows/extraction/sqlbot_core/router_agent.py` | `extraction/core/router_agent.py` | Rule-based router used by routing. |
| `tableflows/extraction/sqlbot_core/finish.py` | `extraction/core/finish.py` | Final output normalization helpers. |
| `tableflows/extraction/sqlbot_core/state.py` | `extraction/core/state.py` | Typed state compatibility for migrated functions. |
| `tableflows/extraction/sqlbot_core/examples.py` | `extraction/core/examples.py` | Fallback examples used by retrieval. |

The migration was done by copying the non-LangGraph utility modules first, then rewriting imports from `tableflows.extraction...` to `extraction.core...`.

## Exposed Claude SDK Tools

`extraction/tools/core_tools.py` wraps the migrated core as MCP tools:

- `analyze_question`
- `get_schema_context`
- `rank_datasources`
- `suggest_join_hints`
- `validate_sql`
- `execute_sql`
- `diagnose_sql_result`

The MCP layer is intentionally thin: it converts SDK tool arguments into core function calls and returns compact JSON payloads.

## Not Migrated Into Main Path

| Legacy component | Reason |
| --- | --- |
| `graph.py` / `nodes.py` LangGraph workflow | Claude SDK is now responsible for orchestration. |
| `InternalSQLBotAgent` fixed pipeline | Would duplicate or override the SDK agent's autonomous planning. |
| Default LLM-powered legacy substeps | They would add hidden calls and make cost attribution harder. |
| Benchmark oracle/gold helpers | They are only valid for evaluation, not agent input. |

## Fairness Boundary

Fair HDR-Bench runs may use:

- question text
- datasource files selected by the level policy
- table names
- actual dirty column names
- dtypes
- sample values
- row counts
- deterministic join/schema hints inferred from exposed files

Fair HDR-Bench runs must not expose:

- `gold.sql`
- `gold.csv`
- `column_mapping_by_split`
- `table_registry_by_split.l3` for l3 full-view selection
- `l3/oracle`
- `l3/trimmed`

Assisted or upper-bound experiments must use explicit flags and be reported separately:

- `--use-column-mapping-hints`
- `--l3-use-registry`

The runner writes `evaluation_mode` into every row and summary:

- `fair`
- `column_hint_ablation`
- `l3_registry_ablation`
- `column_hint_ablation+l3_registry_ablation`

## Validation

Current local checks:

```powershell
python -m compileall extraction
rg -n "tableflows\." extraction
```

Local non-LLM smoke:

```text
case=spider__aircraft__04821, tables=2, execute gold SQL success=True, rows=7
```

