# Optional caller-plan execution before model rewriting

## Motivation and boundaries

The archived blind selector scored 15/62, below the existing enhanced route's
16/62. Its 19/62 oracle coverage was not achieved. The default remains unchanged.
The next hypothesis is to avoid asking a second model to rewrite a complete SQL
plan that the caller already supplied. This is a distinct, optional generation
route, not a claim that the caller's SQL must be correct.

This work is generic: no task IDs, reference answers, expected row counts or
benchmark-specific SQL appear in the product route. It requires an explicit SQL
proposal. A natural-language-only request without one still uses the normal
model route. An outer agent may have spent tokens producing that proposal;
zero-model execution refers ONLY to this module invocation, not the whole task.

## Product interface

`ExtractionEntry.extract(..., declared_sql=sql)` first attempts the supplied
read-only query using the ordinary local execution boundary. Omitting this
argument preserves the existing model path.

- Only supported named local inputs are accepted. Unknown inputs, dynamic file
  reads, mutations, volatile plans and unsupported constructs are refused.
- Compilation never invents filters, joins, aliases, deduplication or business
  rules. The submitted query and its provenance hashes are retained.
- Execution errors or missing explicitly required columns fall back to the
  ordinary model route once. Star outputs are checked after execution.
- An explicit enforced output-contract violation or unverified contract also
  falls back. A valid empty result is not rejected just for being empty.
- The receipt reports compilation/execution and observed schema/counts, not
  semantic correctness. A wrong business population can still pass these checks.
- Shared task/request budgets remain the caller's responsibility. No extra
  model request, grace round or hidden retry is introduced by this module.

The DBT module adapter exposes `module_plan_mode='compiled_first'`. It is opt-in,
enhanced-arm only, and applies only after logical inputs were successfully
prepared. Dynamic macros or unscoped inputs retain the existing model route.
Both trial and paired CLI runners expose `--module-plan-mode compiled_first`;
the mode is recorded in configuration and the offline-preflight policy proof.

## Offline evidence

No new model or balance requests were made for this work. Original formal
scores and saved artifacts were not modified.

The saved-call compilation audit inspected 122 calls. Forty-six calls across
23 tasks were supported by the narrow literal compiler; this is coverage, not
quality. Changes in projections, joins or aggregates are observations rather
than proof that either plan is wrong.

Four first-call replays were chosen by smallest public input bytes, not score
labels. They verified captured request hashes, public input hashes, primary
logical definition hashes, and original input schemas/counts before executing
both SQL variants on the same inputs. No official correctness labels were read.

| Task | Caller-plan output | Saved generated output | Actual Entry route |
| --- | --- | --- | --- |
| hive001 | 510 rows, 4 columns | Identical result bag | Executes, no model fallback |
| netflix001 | 109 rows, 8 columns; missing three required date fields | 95 rows, 11 columns | Refuses incomplete output, requests fallback |
| mrr002 | 410 rows, 13 columns | 410 rows, 12 columns | Executes; extra metric is not a correctness certificate |
| mrr001 | 410 rows, 12 columns | Identical result bag | Executes, no model fallback |

Actual Entry elapsed 0.17-0.49 seconds in these small replays. This is not
whole-task latency or a speed estimate for all datasets. The fallback was a
network-disabled stub that recorded the routing decision; it generated no SQL.
Owned temporary workspaces were removed after each case, retaining small JSON
reports only.

Artifacts:

- `runs/spider33_20261022/literal_plan_candidate_audit_r1.json`
- `runs/spider33_20261022/declared_plan_execution_r5/report.json`
- `runs/spider33_20261022/declared_plan_offline_preflight_r1/`

The real CLI offline preflight also completed Entry execution, logical-input
roundtrip checks, public-context construction, DBT parse and scorer self-match.
It verified both the ordinary mocked generation route and zero-model declared
execution; it did not perform an official model evaluation.

## Generic compatibility fixes discovered during verification

Parquet DATE columns were being loaded as timestamps with the installed pandas
path. A real DATE/TIMESTAMP/NULL fixture reproduced the error before the fix.
The pandas path now requests date objects when that API is supported; the
DuckDB fallback also preserves dates. Timestamp columns remain timestamps.
Older pandas signatures do not receive unsupported arguments. See the
[pandas Parquet API](https://pandas.pydata.org/docs/reference/api/pandas.read_parquet.html).

The installed SQLGlot 30.23.0 no longer accepts the older `infer_schema`
qualification argument. The binding diagnostic now passes it only when the
installed signature supports it. Actual CTE, join, unknown-column, read-only
and both-signature tests pass; validation is not disabled. Compatibility tests
do not retroactively establish the dependency versions used by old experiments.

## Verification and next measurement

The combined focused regression suite passed 201 tests, including Entry
routing, real DuckDB execution, DATE preservation, SQL scope checks, module
snapshots, output contracts, queue accounting and archived selector replay.

This route is experimental and remains opt-in. No new complete Spider accuracy
has been measured and neither 30% nor 33% has been reached. Before any paid
comparison, freeze identical source/type fixes, inputs, context and shared
20-request limits in both arms, varying only declared-plan routing. Use fresh
bounded authorization: the archived selector's USD2 grant is closed. Do not
combine diagnostic successes into the old 16/62 score.
