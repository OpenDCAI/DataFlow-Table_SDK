# Public upstream execution and nullable-Boolean evidence

## Result

The new Airport candidate passes the official isolated DuckDB matcher. Both
missing target models were generated afresh through the real ExtractionEntry,
using two actual model requests total (one per model), followed by local DBT
execution and official scoring. No historical target answer was reused.

This is a targeted diagnostic on a known failure, not a new random sample,
paired causal estimate, or fixed62 benchmark result. The closed cohort remains
18 confirmed correct / 62, with seven unscored. Do not add this selected success
to that cohort or describe the 33% goal as achieved.

## Mechanism

The offline prototype executes only unchanged, explicitly declared public
upstream SQL. It excludes all missing target models, verifies the dependency
closure and original source preservation, and exports typed inputs. Airport's
three prepared inputs contain 1,600 distance pairs, 7,698 airports and 202
arrivals. Preparation took about 14 seconds for DBT parse and execution, with
zero model calls. Export and verification time is additional.

The first two-call candidate generated the distance table but returned zero
arrival-summary rows. Its SQL filtered `is_code_share = FALSE`. In the actual
input the field has 66 TRUE, 136 NULL and zero FALSE observations, so that
predicate excludes every row. The query executed; this was not a SQL syntax
or transport failure.

The generic product change adds observed TRUE/FALSE/NULL counts only for
nullable Boolean columns when value sampling is enabled. The source scope is
explicitly the loaded rows, not a guaranteed global population. Associated
guidance explains SQL NULL semantics without prescribing that NULL means FALSE.
It does not change values, rewrite queries, consult benchmark gold, or add
model calls. Numeric 0/1 and textual flags are not coerced into Boolean facts.

With the same prepared inputs and per-model call limit, the new candidate
generated 40 distance rows and seven arrival-summary rows. The model itself
chose an explicit FALSE-or-NULL predicate. DBT built both targets and the
official whole-task matcher returned one correct submission. The two HTTP
calls took 95.775 and 27.442 seconds; this excludes local preparation/scoring
and the diagnostic quota-guard waiting time. This one outcome does not prove
general reliability or isolate the effect from generation variability.

Public-upstream preparation is still an experimental adapter, not enabled as
the default product route. The nullable-Boolean evidence is in the current
Extraction source. Synthea cannot use the unchanged-upstream route yet: its
public project lacks required macro implementations. TPCH has a dependency
between missing targets and needs staged scheduling/materialization rather
than treating the missing prerequisite as a supplied input.

## Negative Evidence And Cost

The separately authorized Synthea public-constraint pair did not establish an
improvement. Off submitted an officially wrong result after 20 calls; on hit
the declared 1,800-second infrastructure watchdog with 18 starts/17 terminal
receipts and no final submission. On is unscored, not a valid wrong answer.
One completed HTTP request took 588.193 seconds. Queue/network/model-compute
attribution is unknown; the interrupted request's usage is also unknown.

Observed account movement was USD0.861182 for Synthea, USD0.025356 for Airport's
first candidate, and USD0.025434 for the new passing candidate. These are
separate cached account windows, not a final per-request provider invoice.
The missing Synthea receipt must not be interpreted as zero usage or billing.
There were 42 actual request starts across these diagnostics, with 41 terminal
receipts. No paid process remains from these runs and no cohort was restarted.

## Transfer Checks

The actual OpenAI-SQL-agent schema payload is unchanged on all 60 HDR tasks
when comparing the frozen pre-change column profiler with the current one.
These tasks therefore do not exercise the added Boolean evidence. Replaying
their same saved SQL on the current engine gives 52/60, with zero execution
regressions; this is not a fresh model-quality measurement. The focused source,
feedback, bounded-repair, adapter and public-ancestor test selection passes
103 tests. No new BIRD accuracy measurement has been run.

## Evidence

- `runs/spider33_20261026/airport_declared_ancestor_build_r2/report.json`
- `runs/spider33_20261026/airport_ancestor_entry_r2/`
- `runs/spider33_20261026/airport_ancestor_entry_r3/local_build/report.json`
- `runs/spider33_20261026/airport_ancestor_entry_r3/runtime.zip`
- `runs/spider33_20261026/airport_ancestor_entry_r3/quota_checks.jsonl`
- `runs/spider33_20261026/synthea_public_contract_pair_r1/diagnostic_summary.json`
- `runs/spider33_20261026/nullable_boolean_hdr_schema_audit_r1.json`
- `runs/spider33_20261026/nullable_boolean_lightweight_replay_r1.json`
