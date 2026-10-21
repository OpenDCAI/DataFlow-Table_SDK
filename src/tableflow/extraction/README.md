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

### General SQL Guardrails

The public entry and default hybrid pipeline share robust model-JSON parsing,
schema/value-backed SQL guidance, and read-only AST validation. Adaptive
planning expands evidence for opaque columns, ambiguous output bindings, or
uncertain join routes rather than table count alone. Repeated planning
details are compacted; the complete base schema remains available. The fast
agent avoids re-executing an identical failed SQL query; each new execution
clears stale success state. None of these behaviors uses benchmark answers or
official scorer feedback.

Datasource-set planning covers explicitly named question dependencies as
well as output columns. This is conservative lexical evidence, not proof of
complete semantic coverage. Candidate joins include bounded sample row
coverage, observed uniqueness and fanout; partial samples are downweighted.
Normalized IDs are only candidates, with collision checks, not verified keys.
Each column is profiled once per candidate-ranking pass.

For local CSV/SQLite/Parquet queries, `sql_history[].result_quality` records
the origin of directly projected all-null fields. A simple LEFT JOIN query
may use one cached local diagnostic query to distinguish unmatched rows from
real nulls. Complex scopes remain unverified. This is observation only:
it does not reject valid optional joins, rewrite answers, or trigger an
additional model call. No model output/turn budget is increased.

`ExtractionEntry(semantic_contract_mode="enforce")` is the default. It returns
recoverable feedback for clearly requested ordering/top-N omissions or numeric
row-cap mismatches, leaving the agent to correct SQL. Checks recognize limited
English and Chinese expressions, distinguish time windows, percentages and
per-group ranking, and warn on uncertain nested cutoffs. They are not a
semantic correctness guarantee. Unrequested DISTINCT only produces
a warning. Use `"observe"` to record checks without blocking execution or
`"off"` to disable the question-contract checks. Read-only validation remains
active in all three modes.

Richer evidence can increase context size and latency. The controlled
development comparison and its limitations are recorded in
`docs/extraction_generalization_20261015.md` at the repository root.
The subsequent evidence-policy revision, request-time decomposition and live
validation limitations are in `docs/extraction_latency_and_policy_20261015.md`.
Bounded evidence changes, offline replay and a four-task live check are in
`docs/extraction_evidence_v3_20261015.md`.

| Environment variable | Purpose | Default |
| --- | --- | --- |
| `EXTRACTION_SDK_MODEL` | model used for the SQL agent (falls back to `DF_MODEL`) | — |
| `TABLEFLOW_VISION_MODEL` | model used for image datasource tools | `claude-sonnet-4-6` |
| `DF_API_KEY` / `ANTHROPIC_API_KEY` / `ANTHROPIC_AUTH_TOKEN` | API key | — |
| `DF_API_URL` / `ANTHROPIC_BASE_URL` | base URL | — |

## Usage

The optional `fast_context_mode="format_adaptive"` route uses bounded local
key-format evidence to select a grounded observation packet only where supported.
It preserves the complete schema and does not add model calls for routing.
The default remains `adaptive`. Its single 60-task development evaluation,
accounting and important semantic limitations are documented in
`docs/extraction_grounded_evidence_20261019.md`; this is not a held-out accuracy claim.

The experimental `fast_precision_review=True` option performs at most one
post-execution model review when specific entity-membership or result-grain
discrepancies are observed. Uncorroborated output-name competition is diagnostic
only: a paired pilot found no corrected answers from those extra requests.
The guard covers both fast and SDK-repaired
answers. It does not automatically substitute fields or change row limits.
Proposed changes must preserve unrelated SQL clauses, may not fabricate NULL,
and must clear the observed diagnostics; otherwise the original result remains.
All review attempts, including rejected proposals and unknown timeout usage,
are retained in usage and semantic-review histories. This option is off by
default pending quality/cost validation and does not establish correct semantics
for anonymous fields whose meaning is not present in the data documentation.

`fast_singular_grain=True` is a separate, zero-model-call experiment implementing
the existing singular-superlative convention with an explicit lowest-identity
tie policy. It only caps an already ranked/filter-ranked, multi-row answer when
all projected properties belong to one entity with one fully observed, nonnull,
unique identity key. The key is physically named, or verified as the single
parent key in an existing complete, lossless JOIN. Numeric overlap alone does
not infer a new JOIN or relationship. It preserves predicates and existing ranking, adds that
identity as a stable tie breaker, and returns one entity. Plural/all-ties,
per-group, aggregated, documented, ambiguous-key and already-limited queries are
unchanged. This opt-in convention may differ from a reference's unspecified tie
choice; it is not a way to infer missing business requirements from an answer.

The experimental `fast_descriptive_binding=True` is a separate opt-in type
preference, not a semantic field declaration. For an anonymous numeric/encoded
field projected as a description, it can use the sole unused same-entity text
attribute when two other text attributes are already selected and complete
bounded observations are available. It does not apply to explicit semantic
documentation, named numeric properties, ambiguous candidates or complex query
shapes. It preserves real source nulls, other output values, row multiplicity,
predicates and joins and makes no model call. Every accepted change records its
heuristic basis. An ambiguous request can still be interpreted incorrectly;
the default remains off because caller review and held-out validation are still
needed. The opt-in combined configuration completed the unchanged 60-task
development cohort at 52/60, with scoring/SQL/source/accounting audits; see
`docs/extraction_goal52_results_20261020.md` for reproduction, latency, tokens,
all-null field ambiguity and the limits of this non-held-out result.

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
