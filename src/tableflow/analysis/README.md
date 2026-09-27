# TableFlow Analysis

Question-driven data analysis. Instead of wrapping every request into a fixed
report shape, the route first uses local (zero-model) rules to judge how
complex the question is, then picks the cheapest execution path that can
still answer it correctly.

## Execution And Delivery Routing

Two independent decisions are made before any model call: how much work the
question needs (execution mode) and what shape the answer should take
(delivery mode).

| Execution mode | Fits | Execution | Default delivery |
| --- | --- | --- | --- |
| `quick` | a single metric, Top N, mean, share, a directly-answerable lookup | one agent, targeted computation | chat answer |
| `standard` | several related sub-questions, comparisons, explanations, trend/relationship analysis | one agent with self-consistency checks | chat answer |
| `expanded` | open-ended analysis over multiple or heterogeneous sources | independent per-source tasks in parallel, cross-source verification on demand | chat answer |

Delivery mode does not follow from execution mode. `report.md` is only
generated when the user explicitly asks for a formal report
(`delivery_mode=report`); every other case stays `chat`. The router makes
this decision from the current question, the number of sub-questions, the
number of sources, and their data types — it does not spend a model call to
classify the request.

## Design Rationale

The core bet is that most analytical questions don't need a full multi-agent
investigation, and paying for one anyway is a latency and cost problem, not a
quality improvement. `quick` and `standard` intentionally run as a single
agent: sub-agents add coordination and synthesis overhead that only pays off
once a question genuinely spans independent data sources. `expanded` is the
one mode that fans out, and even then only per-source (capped at a small
number of parallel source analysts), not per sub-question.

Answer construction follows a few fixed principles rather than a template:

- The first paragraph answers the question; it does not restate the plan.
- Section headers come from the question itself, not a fixed taxonomy of
  "insight types".
- Every material number must be traceable to a source and a computation.
- Recommendations are only made when the evidence supports them; correlation
  is never presented as causation.
- The main chain, any sub-agents, and the verification agent all use the same
  model — there is no fallback model that could silently produce
  lower-quality output.

## Latency Optimizations

1. Routing runs locally with no model call, avoiding a classification round
   trip before the real work starts.
2. The input manifest is injected into the prompt up front, so the model
   doesn't spend tool turns just enumerating the directory.
3. The MCP tool server is trimmed by data type — a tabular-only task never
   sees image or charting tools.
4. `quick` and `standard` (single-agent modes) never spin up sub-agents and
   never explore files one at a time.
5. `expanded` only parallelizes at the source level, capped at a small number
   of source analysts.
6. Structured output uses the Claude Agent SDK's JSON Schema support, so the
   normal path never needs an extra JSON-repair turn.
7. Evidence computation uses soft/hard convergence bounds and reserves a
   separate turn for final answer delivery; these internal parameters are not
   surfaced to the user.

## Process Events

Each run emits `analysis_event` records that a frontend can replay without
exposing the model's hidden reasoning:

```json
{
  "type": "analysis_event",
  "seq": 5,
  "phase": "compute",
  "status": "completed",
  "title": "Group aggregation · sales.csv",
  "detail": "Grouped into 12 result groups",
  "elapsed_ms": 4821,
  "duration_ms": 318,
  "tool_name": "mcp__insight__groupby_agg",
  "tool_use_id": "..."
}
```

Phases:

- `route` — choose quick/standard/expanded execution and chat/report delivery.
- `prepare` — build the prompt, trim the candidate tool set.
- `inspect` — read tables, databases, text, or images.
- `compute` — filter, aggregate, rank, correlate, time-series.
- `delegate` — parallel sub-tasks in expanded mode.
- `recover` — bounded recovery or escalation only.
- `needs_input` — waiting on the user when a field, file, or business
  definition is missing.
- `synthesize` — assemble the final answer.
- `complete` — persist the answer or report.

## Output Structure

```jsonc
{
  "response_type": "direct_answer | brief_analysis | analysis_report",
  "answer": "user-facing Markdown answer",
  "summary": "short summary",
  "key_findings": [
    {
      "title": "title relevant to the question",
      "finding": "conclusion with numbers and units",
      "evidence": ["computation or observation backing the finding"],
      "sources": ["sales.csv"],
      "confidence": "high | medium | low"
    }
  ],
  "supporting_details": [],
  "recommendations": [],
  "limitations": [],
  "synthesized_insights": [],
  "raw_insights": [],
  "detailed_appendix": {
    "analysis_plan": [],
    "per_source": {},
    "image_findings": [],
    "cross_findings": []
  }
}
```

`synthesized_insights` and `raw_insights` are kept for downstream SDK
compatibility but no longer require any fixed prefix.

## Persisted Files

Every run saves:

- `result.json` — structured answer.
- `transcript.json` — model messages and tool calls.
- `usage.json` — tokens, cost, routing decision, time-to-first-token, and
  per-phase/per-tool durations.
- `events.json` — structured process events for frontend replay.
- `report.md` — only for the `analysis_report` path.

## Package Layout

```text
analysis/
  insight_entry.py   Public entry point: InsightEntry, run persistence
  routing.py           execution/delivery mode routing rules
  config.py             runtime configuration
  agents/                orchestrator and source-analyst agent definitions
  tools/                  MCP tools: inspection, computation, evidence
  prompts/                 system prompts per execution mode
  utils/                    shared helpers (provenance, serialization)
```

## Configuration

### Optional Python Execution

`InsightEntry(sandbox_image="sha256:<installed-image-id>")` or the environment
variable `INSIGHT_SANDBOX_IMAGE` enables `execute_analysis` after Docker
preflight. Passing an empty string explicitly disables the tool. The model
opens table snapshots first, then submits handles and Python code that assigns
compact JSON metrics to `result`. pandas/scipy/sklearn run inside the container;
only selected snapshots are mounted. Input source files remain unchanged.

The backend defaults to off and requires a locally installed immutable image
and a working local Docker daemon with resource controls. A configured but
unavailable backend fails before the agent query; no host execution fallback
is available. Call count, execution time and returned output are bounded.

Setup, acceptance checks and limitations are documented in
[`packages/tableflow-bench/sandbox/README.md`](../../../packages/tableflow-bench/sandbox/README.md).
Real container acceptance is still pending on the evaluation host; offline
unit tests do not establish isolation or model accuracy improvements.

### Table Snapshots And Read Options

Each analysis attempt owns an independent MCP dataset session. Call
`list_sheets(path)` for Excel discovery, then `describe_table` with explicit
`sheet`, `encoding`, `separator`, or zero-based `header_row` when needed.
CSV/TSV defaults to strict UTF-8 with BOM support. Other encodings must be
selected explicitly; malformed rows are never skipped to make a read succeed.
Read failures include actionable diagnostics instead of a generic empty table.

`describe_table`, `list_columns` and `pandas_query` return a `dataset_id`.
Pass that string as `path` to subsequent tools. A handle pins the loaded
table, worksheet and filter lineage for the current analysis attempt:

```text
describe_table(path="book.xlsx", sheet="Data") -> dataset://A
pandas_query(path="dataset://A", expr="region == 'west'", limit=5) -> dataset://B
groupby_agg(path="dataset://B", by="category", value="revenue", agg="sum")
```

The final aggregation uses every matching row, not the five preview rows.
Aggregation outputs include `input_dataset_id` for provenance; this handle
refers to their input, not to the aggregate output. Read options cannot be
changed on a handle. Reopening the original filename does not implicitly
inherit a previous filter or sheet choice.

Tools accept `where` before query/aggregation. Projections reject unknown
columns instead of silently falling back to all columns. Changed source files
are detected using size/mtime; existing handles retain their loaded snapshots.
Handles cannot cross analysis sessions, and file paths are resolved within
the analysis folder, including symlink checks.

Results are bounded to 32 KiB. Preview truncation is explicit and does not
truncate the stored dataset. A session accounts for at most 64 handles and
512 MiB of retained DataFrames; exceeding these limits returns an error.
This is a retained-memory budget, not an operating-system RSS limit or a
sandbox. A large file can still require substantial memory during parsing;
out-of-core processing and generic code execution are separate work.

The existing `core.load_table` interface used by other modules is unchanged;
Analysis uses the new strict `core.read_table` interface. Legacy `.xls` support
requires the declared `xlrd` dependency. No dataset-specific paths or aliases
are embedded in the product code.

| Environment variable | Purpose | Default |
| --- | --- | --- |
| `INSIGHT_SDK_MODEL` | model used across the whole analyze chain | `claude-sonnet-4-6` |
| `INSIGHT_SDK_CHART_DIR` | directory for analysis-generated charts (legacy) | `./_charts` |
| `DF_API_KEY` / `ANTHROPIC_API_KEY` | API key | required |
| `DF_API_URL` / `ANTHROPIC_BASE_URL` | custom gateway | optional |

`INSIGHT_SDK_FALLBACK_MODEL` no longer takes effect in `analyze`, to keep
quality and latency consistent across a single model.

## Usage

Generated Python execution is opt-in. Use `InsightEntry(execution_backend="local")`
or `INSIGHT_EXECUTION_BACKEND=local` only for explicitly authorized host execution.
This backend does not isolate host files or networking; it is not a security
sandbox. `execution_backend="disabled"` overrides environment configuration.
Docker remains available via a pinned `sandbox_image`. See the
[execution setup](../../../packages/tableflow-bench/sandbox/README.md) for limits.

For multi-step analysis, `execution_budget="extended"` explicitly raises bounded
tool/Python budgets; pass `max_turns=40` to allow the larger route turn limits.
The default `balanced` budget is unchanged. Local snapshots are compressed and
bounded. NumPy and missing/nonfinite results are normalized with explicit
metadata; null metrics are unavailable values, not verified zeros.

`efficiency_mode="compact"` (or `INSIGHT_EFFICIENCY_MODE=compact`) is an opt-in
model-facing contract with two string fields: full `answer` and one-sentence
`summary`. The public result keeps the usual keys via local normalization;
unused findings/appendix fields are empty, not fabricated. Put every requested
analysis, method, source and material limitation in the answer. Default `off`
preserves the original schema and prompt.

Compact mode defaults row previews to 10 and selected aggregate previews to 30;
explicit limits and complete dataset handles remain unchanged. An execution's
stdout is suppressed only if it is an exact structured JSON duplicate of result;
the full stdout stays in the execution artifact. Extra observations, errors and
normalization warnings are retained. Tool/turn and Python resource budgets are
not changed by this mode. This branch is based on `a688667` and does not include
the later effect-round coverage/claim checks or synthesis-only quality repair.

`scope_mode="declared"` (or `INSIGHT_SCOPE_MODE=declared`) optionally adds
`prepare_analysis` when Python execution is enabled. Open tables first, then
declare the requested population, question facets, actual row filters and
category dimensions. The tool returns full filtered handles, before/after row
counts and bounded inventories of original levels. Python execution in this
mode rejects handles without a declaration. Scope metadata propagates to
derived filtered/projected views and execution snapshots.

This is a data-scope aid, not independent interpretation of the user request:
the agent chooses filters and may still choose incorrectly. No question-specific
geographic/category rules exist in the core. Descriptive/inspection tools stay
available before scope declaration; defaults remain off. The final output still
has only answer/summary in compact mode, with no effect-round audit schema.

```python
from tableflow.analysis import InsightEntry

entry = InsightEntry(
    model_name="claude-sonnet-4-6",
    base_savedir="./tableflow_runs/analysis",
)

result = entry.analyze_folder(
    "/path/to/data",
    question="Which customer contributed the most revenue?",
)
print(result["answer"])
```

Force a formal report:

```python
result = entry.analyze_folder(
    "/path/to/data",
    question="Please produce a full business analysis report",
    output_mode="report",
)
```

Command line:

```bash
python -m tableflow.analysis.insight_entry /path/to/data --output-mode auto
```
