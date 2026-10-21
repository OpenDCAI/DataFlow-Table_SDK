# Extraction latency diagnosis and adaptive evidence revision

Date: 2026-10-15. Changes remain local on `dev/extraction-paper-20261015`.
This follows `extraction_generalization_20261015.md`; that document's 38/60
answer-match result belongs to v1, not the newly revised v2.

## Where The Observed Time Went

These are sums of request durations allocated over all 60 tasks, not
wall-clock runtime under four workers. The saved gateway ledger provides
HTTP duration but no separate queue, first-token, prefill or decode timing.

| Mean seconds per task | Original baseline | v1 | Difference |
| --- | ---: | ---: | ---: |
| Initial model HTTP request | 7.978 | 22.013 | +14.034 |
| Repair HTTP requests, averaged over all tasks | 3.861 | 4.583 | +0.722 |
| Everything outside measured HTTP requests | 0.736 | 0.613 | -0.123 |
| End-to-end extraction | 12.575 | 27.208 | +14.633 |

About 96% of the observed increase is located in the first model-request
phase. This is a timing attribution, not proof that 96% was caused by any
particular code change. Local SQL execution, schema/evidence preparation,
SDK handling and saving together are under one second per task on average.
More local computation or more repair rounds is not the main explanation:
repair requests decreased from 20 to 14.

The first-request input usage increased from 79,857 to 311,559 tokens over
60 tasks; output increased from 34,920 to 45,606. Eighteen v1 first responses
finished with `length`, versus zero originally, at the unchanged 1,200-token
cap. This is an upstream truncation signal, not proof of 18 incorrect answers;
some truncated responses still contained usable SQL. Redundant evidence and
verbose output were genuine weaknesses of the v1 prompt design.

However, tokens alone do not explain the timing shift. Sixteen matched tasks
with both input and output token ratios between 2/3 and 1.5 still changed
from 8.60 to 23.43 seconds per initial request on average. Instructions can
affect model processing, and network/upstream service conditions can vary.
The runs were sequential rather than interleaved, so these effects cannot be
causally separated. No assertion that the gateway alone is responsible is
supported. Fast generation directly uses Chat Completions, not the repair
protocol bridge, so a repair-bridge delay cannot explain those first requests.

Reproduce this analysis without model calls:

```powershell
.\.venv\Scripts\python.exe packages/tableflow-bench/extraction/scripts/analyze_extraction_runtime.py `
  --run runs/extraction_baseline15_claude_20261015 `
  --run runs/extraction_generalized_v1_claude_20261015 `
  --output runs/extraction_runtime_diagnosis_20261015.json
```

## Revised Evidence Policy

The initial fast attempt no longer expands context merely because multiple
tables exist, or because a schema contains more than three tables.

- Base schema, column samples and existing join hints remain available.
- Opaque column names, unmatched output aliases or multiple physical matches
  trigger semantic evidence. Aggregate aliases need not match physical columns.
- Multi-table ambiguity, or an explicitly requested join without a single
  existing hint, triggers datasource-set evidence. A hint is not treated as
  proof of a correct JOIN; it is only a cheap initial-path selection signal.
- Repeated full candidate lists, duplicate join hints and repeated samples
  are removed from the extra planning packet. It remains advisory.
- `fast_context_mode` retains `off`, `adaptive` and `full`. These modes govern
  the initial planning packet, not the repair agent's evidence tools.
- The response instruction asks for only relevant bindings/SQL and a short
  final sentence, without echoing the schema or emitting alternative plans.
  No model response cap or turn budget was increased.

An offline reconstruction compared original, measured-v1 and current prompts
for all 60 fixed tasks. It makes no model calls and counts characters, not
provider tokens:

| Mean characters per task | Original | v1 | Revised v2 |
| --- | ---: | ---: | ---: |
| System + user messages | 5,789 | 8,563 | 5,815 |
| Extra planning evidence | 2,326 | 4,164 | 1,227 |

Relative to v1, message length decreases 32.1% and extra planning length
decreases 70.5%. Twenty-two tasks use only intent plus the base schema;
38 still receive expanded evidence. This does not establish equivalent
answer quality or a proportional latency/token reduction.

Audit artifact: `runs/extraction_prompt_audit_20261015.json`. Reproduce using
`scripts/inspect_extraction_prompts.py` within the extraction benchmark package;
it reconstructs the original source from Git and v1 from its retained source
snapshot. It never passes gold answers to the product agent.

## Revised Question Contract

Enforcement remains enabled, but ambiguous interpretations are advisory:

- Exclude time windows, character/word/byte slices, percentages, quoted
  literals and clear subset-count/minimum requests from exact result-row caps.
- Recognize explicit Chinese row-count and ordering requests as well as
  the existing English forms; this is not unrestricted multilingual NLU.
- Distinguish global top-N from per-group top-N. A global LIMIT is not
  sufficient evidence of a per-group cutoff. Unverified group semantics
  produce warnings rather than an arbitrary global-limit requirement.
- Verify numeric global LIMIT/FETCH counts when available.
- Recognize filtered rank/row-number cutoffs; an unfiltered window alone
  no longer passes. For per-group recognition, partitioning is required.
- A nested query is no longer silently assumed to satisfy top-N. Uncertain
  nested cutoffs receive a warning rather than an unsupported hard rejection.
- Honor common negated sorting requests. DISTINCT remains advisory.
- For a scalar aggregate over a sorted subset, warn rather than demand
  meaningless ordering of the final scalar result.

These are structural omission checks, not a full equivalence verifier. They
do not prove correct join keys, rank partitions, filter semantics or sort keys.
`observe` and `off` remain available.

## Verification And Bounded Live Check

Current lightweight, generalization and audit tests: 65 passed. The full
archived suite has 247 passes and the same nine pre-existing BIRD compatibility
failures; those remain outside this change's scope.

A full 60-task v2 check was started but deliberately stopped rather than
spending through repeated request failures. Eleven scored records were
aggregated before stopping scheduling; 16 request completion/error events
were retained in total as active workers drained. Three requests timed out
at approximately 90 seconds, while other short responses took tens of seconds.
This partial run is not a comparable accuracy result or a latency acceptance
test. Do not substitute its results into either complete 60-task table.

The live ledger retains 127,956 input and 3,842 output tokens from 13 responses
with usage. Three timed-out requests have unknown usage. No verified USD price
is configured, so cost is unknown, not zero. The launch did not yet have a
write-ahead request journal, so complete provider-side cost cannot be certified.
The preceding local Windows process-pool startup failure is also retained
separately and not hidden as a model failure.

Paths:

- `runs/extraction_generalized_v2_checked_claude_20261015/run_interruption.json`
- `runs/extraction_generalized_v2_checked_claude_20261015/usage-ledger/`
- `runs/extraction_generalized_v2_claude_20261015/startup_incident.json`

For future checks the runner now journals each attempt before dispatch,
links its completion by attempt ID, reports unfinished attempts, and stops
scheduling after two request-infrastructure failures by default. SQL/agent
failures do not trigger that infrastructure classification or automatic
retries. A `stop-requested` marker permits bounded manual stopping. These
are evaluation safeguards, not additional product time/token constraints.

No live workers from this check remain. Revised end-to-end quality and speed
still require a complete controlled check under stable request conditions.
