# Scope-Aware Repair Binding Checks

## Observed Defect

The repair tool flattened table aliases across an entire SQL tree and resolved
columns against all physical tables simultaneously. It did not give CTEs or
derived tables their own output schemas. This incorrectly rejected valid CTE
aliases, reused aliases in independent subqueries, projection aliases inORDER BY,
and coalesced columns inJOIN USING. These observations were reproduced against
actual DuckDB execution, not inferred from a model's confidence.

The affected function is `ast_diagnostics` in the general Extraction repair
tools. Both candidate registration and `submit_repair` use its blocking issues
before normal execution. This is not a Spider-specific score or timeout change.

## Change

`core/sql_binding.py` now qualifies a diagnostic COPY of the tree using the
declared source schemas and resolves references within each query scope.
CTE/derived output columns, correlation and dialect-specific alias/USING rules
are considered. Original SQL, rows, source populations, call limits, model prompts
and completion deadlines are not rewritten by this helper.

Known invalid tables, columns, qualifiers and ambiguous local columns still
produce blocking issues. Unsupported schema/scope details are reported as
unverified, not asserted to be valid. Existing read-only checks and the actual
executor remain mandatory; clearing static binding does not certify execution
or business semantics. No additional model call or source-data scan is added.

## Offline Evidence

The frozen paid cohort and its scores remain unchanged. Additive replay used
actual captured repair packets, source-schema context and static tool rejections.
Repeated copies of the same SQL/schema pair in later requests were deduplicated.

| Evidence | Count |
| --- | ---: |
| Decoded recorded repair requests |85 |
| Distinct blocked SQL/schema pairs |69 |
| Distinct pairs recorded as static tool rejections |53 |
| Those pairs with no new binding block |49 |
| Those pairs clearing the full static gate |47 |
| Tasks whose recorded diagnostics changed |13 |
| Offline regression tests passed |136 |
| New model calls / API cost |0 / USD0 |

Two of the49 still have unexpected output names and remain rejected by the full
static gate. None of these counts is a new submission or an accuracy result.
The replayed diagnostic pass averaged44.69ms, maximum171.26ms across69 pairs;
this is a local observation, not a whole-agent latency improvement claim.

For a further full-data execution check, public starting files were verified
against the paid run's recorded hashes. Full export round trips, table row counts
and column names/types had to match the original captured runtime exactly before
replaying saved SQL. No gold file, generated substitute answer, model call or
edited public data was used.

| Task | Saved rejected queries replayed | Actually executed |
| --- | ---: | ---: |
| airport001 |3 |2 |
| greenhouse001 |3 |3 |

The remainingairport001 query still fails a real boolean conversion, confirming
that the execution boundary was not bypassed. Greenhouse outputs were2 rows;
the two executable Airport outputs were7 rows. These outputs were not scored as
new formal results and were not merged with any prior result.

Tests cover valid and invalid CTEs, subqueries, aliases, correlated/LATERAL
queries, recursive CTEs,JOIN USING/NATURAL, schema qualification, actual repair
submission and preservation of execution failures. Existing join-safety,
bounded-repair, module-boundary, output-contract and candidate tests also pass.

## Limits And Next Validation

This corrects a verified general repair-path defect. It does not explain every
submitted wrong answer, prove a new62-task success rate, or establish>=33%.
The closed paid cohort remains12/51 valid outcomes with11 unmeasured; the prior
established full-cohort best remains16/62. No historical best-answer union is
allowed, and passing a mocked/offline test is not a substitute for a new run.

The earlier observed-USD20 dispatch grant is exhausted. No new paid evaluation
has been launched. Any future controlled comparison needs fresh authorization,
the same frozen task/data and policy for both versions, and the existing shared
20-call budget. Changes should isolate this binding fix rather than simultaneously
altering source selection, grace, prompts or timeouts.

## Evidence Files

- `runs/spider33_20261022/repair_scope_binding_audit_r2.json`
- `runs/spider33_20261022/scope_rejection_replay_airport_r1/report.json`
- `runs/spider33_20261022/scope_rejection_replay_greenhouse_r1/report.json`
- `packages/tableflow-bench/extraction/tests/test_sql_binding_scopes.py`

Cumulative recorded goal calls remain2217 starts/completions, with the4 historical
HTTP/unknown cases unchanged. Latest observed non-additive account delta remains
USD43.319294; no new balance query or paid attempt was made for this fix.
