# TableFlow Extraction

SQL-based data extraction over structured datasources (CSV / SQLite /
Parquet) and table extraction from image datasources (a screenshot or photo
of a table). The agent(s) decide which tools to call and in what order; the
SDK exposes the datasource/schema/execution primitives as tools rather than
hard-coding a fixed pipeline.

## Pipeline

```text
question + datasource specs
  -> extraction.extraction_entry.ExtractionEntry (default pipeline_mode="hybrid")
  -> extraction.agents.hybrid_sql_agent.HybridSQLAgent
       -> extraction.agents.openai_sql_agent.OpenAISQLAgent   (fast attempt)
       -> extraction.agents.repair_agent.ClaudeRepairAgent    (repair, if the fast attempt is rejected)
  -> extraction.tools.core_tools / repair_tools
     expose schema/routing/validation/execution/diagnosis as MCP tools
  -> DuckDB / native execution
     SQL runs locally; only a short preview is echoed back to the model
  -> table result (+ CSV for downstream stages)
```

The default `hybrid` pipeline runs one low-latency attempt first
(`OpenAISQLAgent`) and only escalates to a Claude SDK repair agent
(`ClaudeRepairAgent`) when that attempt is rejected — most questions resolve
on the fast path without paying for a full agent loop. Setting
`pipeline_mode="claude"` instead skips the fast attempt and calls
`agents.sql_agent.ClaudeSQLAgent` directly for the whole question; this mode
exists for direct single-agent use but isn't the default.

Whichever agent is active is free to call tools in any order and re-plan
after seeing a result — there is no fixed multi-step graph. This trades a
small amount of determinism for the ability to recover from a bad first
attempt (a missing join key, an empty result, a misread column) within the
same turn.

## Design Rationale

Extraction is deliberately kept to one or two agents rather than a
multi-agent pipeline like `processing`. A SQL retrieval task is usually one
coherent unit of reasoning — understand the question, find the right table
and columns, write and execute SQL, sanity-check the result — and splitting
that into specialist sub-agents adds coordination overhead without a clear
win. The tool surface instead does the work of decomposing the problem:

- `analyze_question` — extracts intent (join / aggregation / order / distinct
  / limit) before any SQL is written, so the agent has a plan to check its own
  query against.
- `get_schema_context` — returns a compact schema with table profiles, sample
  values, and join hints, so the agent doesn't need to issue exploratory
  `SELECT *` calls.
- `suggest_join_hints` — proposes join candidates from column-name and
  sample-value overlap when the question spans multiple tables.
- `validate_sql` — a lightweight, non-blocking safety check (rejects
  non-read-only statements, flags obvious risks) that runs before execution.
- `execute_sql` — runs the query locally and returns a short preview; the
  full result is never sent back through the model context.
- `diagnose_sql_result` — turns a suspicious result (empty rows, missing
  alias, likely join/order/distinct mistake) into an actionable hint the
  agent can act on in the same turn, instead of just failing silently.

The result is a tool surface shaped like the sub-tasks a human analyst would
do by hand, with the agent making the sequencing decisions a fixed pipeline
would otherwise have to hard-code.

### Image Datasources

A datasource can also be an image (screenshot or photo of a table). Image
datasources skip the SQL/DuckDB path entirely and are routed to a small set
of vision tools instead:

- `describe_image` — a natural-language description of a chart/table/figure.
- `extract_image_table` — extracts a table image into a GitHub-flavored
  Markdown table, preserving column order and units, so the agent can answer
  the extraction question directly from the Markdown.
- `image_metadata` — basic file metadata (size, extension, resolution) for
  existence/shape checks.

A datasource is classified as an image by file extension
(`.png/.jpg/.jpeg/.bmp/.webp`) or an explicit `spec.type == "image"`. The
schema context returned to the agent marks image tables with a `note` field
pointing at the vision tools, so the agent doesn't try to run SQL against
them. The vision gateway is shared with the `analysis` module. Image tool
registration can be disabled via `ExtractionConfig.enable_image_tools=False`
(enabled by default).

## Package Layout

```text
extraction/
  agents/
    hybrid_sql_agent.py  default pipeline: fast attempt + conditional repair
    openai_sql_agent.py   fast, low-latency single-attempt agent
    repair_agent.py         Claude SDK repair specialist (escalation path)
    sql_agent.py              standalone single-agent mode (pipeline_mode="claude")
  core/
    native_engine.py   datasource loading and DuckDB execution
    schema.py           schema context, table profiles, join hints
    tooling.py           execute/result payload shaping
    validation.py         read-only SQL safety checks
    error_utils.py         SQL error classification
    planning.py             question-intent recognition
    retrieval.py             schema/sample retrieval and candidate hints
    routing.py                 complexity and tool-policy helpers
    router_agent.py             complexity-based routing wrapper
    state.py                     shared agent-run state
  tools/
    core_tools.py       MCP tool wrappers for the primary/fast agent
    repair_tools.py       MCP tool wrappers for the repair agent
    vision.py               image datasource tool re-exports
  config.py             runtime configuration
  extraction_entry.py   task entry point
```

## Configuration

| Environment variable | Purpose | Default |
| --- | --- | --- |
| `EXTRACTION_SDK_MODEL` | model used for the SQL agent (falls back to `DF_MODEL`) | — |
| `TABLEFLOW_VISION_MODEL` | model used for image datasource tools | `claude-sonnet-4-6` |
| `DF_API_KEY` / `ANTHROPIC_API_KEY` / `ANTHROPIC_AUTH_TOKEN` | API key | — |
| `DF_API_URL` / `ANTHROPIC_BASE_URL` | base URL | — |

## Usage

```python
from tableflow.extraction import ExtractionEntry

entry = ExtractionEntry()
result = entry.extract(
    question="name and score for each row where score >= 5",
    datasource_specs=[
        {
            "name": "scores",
            "type": "csv",
            "connection_config": {"file_path": "scores.csv"},
        }
    ],
)
print(result["query_result_data"])
```
