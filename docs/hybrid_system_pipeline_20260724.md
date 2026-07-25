# Hybrid SQL Extraction Pipeline

## 1. Objective and boundary

The production extraction pipeline now uses Hybrid as the default mode. The
goal is to preserve Direct Path latency for routine tasks while invoking
Claude Agent SDK only when the first result fails deterministic acceptance
checks.

This change is limited to the extraction system. It does not modify HDR-Bench
cases, datasource construction, gold results, scoring, or difficulty labels.
The system does not route on `l0/l1/l2/l3`.

## 2. Production control flow

```text
ExtractionEntry
  -> HybridSQLAgent
     -> Direct Path (one model request)
        -> shared Core schema/profile/join evidence
        -> SQL generation
        -> shared Core SQL execution and output contract
        -> deterministic acceptance gate
     -> return immediately when accepted
     -> Claude SDK Repair when rejected
        -> targeted repair prompt with the failed SQL and generation plan
        -> validate_query_plan
        -> execute_sql
        -> deterministic acceptance gate
```

`EXTRACTION_PIPELINE_MODE=hybrid` is the default. Setting it to `claude`
retains the previous full Claude SDK route as an explicit fallback or
comparison mode.

## 3. Core capabilities reused by Direct Path

Direct Path now uses `CoreToolContext` rather than the previous lightweight
SQL-only context. This gives the first model request the following reusable,
deterministic capabilities:

- Complete schema and sampled value profiles.
- Value-overlap join hints.
- Question intent and column-semantic evidence for ambiguous schemas.
- Datasource-set evidence as a non-binding hint; it never removes input
  datasources.
- Shared SQL execution, required-output alias normalization, and result
  contract enforcement.
- A structured generation plan containing selected tables, column bindings,
  join keys, SQL, and confidence.

Adaptive context is based on observable schema properties such as table count,
dirty physical-column patterns, semantic hints, and load errors. Benchmark
difficulty labels are not used.

## 4. Claude repair is deliberately different

Claude is not asked to repeat the original broad generation workflow. It acts
as a repair critic and receives:

- The failed SQL and execution error.
- Rejection reasons such as empty result or missing required columns.
- Result columns, row count, and a short preview when available.
- The Direct Path generation plan and recent SQL history.
- The same datasource schema embedded in the SDK context.

The repair tool surface is intentionally narrow:

- `validate_query_plan`
- `execute_sql`

The repair prompt asks Claude to identify and revise the failed assumption:
column binding, datasource choice, join, predicate, aggregation, or output
contract. It does not repeat broad schema discovery. Failed SQL keeps its
repair opportunity, while accepted SQL returns without entering SDK.

## 5. System robustness change

The shared file loader now falls back from Pandas/PyArrow to DuckDB when a
Parquet encoding cannot be read by the installed PyArrow version. This is a
generic datasource compatibility improvement, not a benchmark exception.

The observed HDR-Bench l3 file `data_rzqp.parquet` failed in PyArrow with a
repetition-level histogram error but loaded successfully through DuckDB as a
5-row, 6-column table. The fallback keeps the full-view datasource present
instead of dropping it or aborting the case.

## 6. Evidence to date

Historical `15 cases x 4 levels` results:

| Route | Exact match | Average latency |
| --- | ---: | ---: |
| Previous Direct Path | 22/60 | 4.25s |
| Previous Hybrid | 28/60 | 12.84s |
| Full Claude SDK | 3/60 | 57.95s |

Local deterministic replay after sharing Core output-contract behavior:

- Previous Direct results recover from `22/60` to `28/60`.
- No previously exact result regresses.
- The six recovered cases are the same six cases previously gained only after
  Hybrid repair, showing that these failures belonged in deterministic system
  handling rather than expensive agent repair.

Live unchanged-benchmark smoke after the Direct Path upgrade:

| Level | Result | Path | End-to-end latency |
| --- | --- | --- | ---: |
| l0 | exact match | Direct | 4.71s |
| l1 | exact match | Direct | 7.70s |
| l2 | exact match | Direct | 8.77s |
| l3 | timeout | Direct then Claude repair | 125.08s |

The l2 result is a new first-attempt success for this case. The l3 result is
not a valid repair-quality measurement: the repair reached the internal
gateway, but 7 of 9 SDK HTTP requests returned `429`, and the case timed out.

## 7. Current conclusion

Hybrid should remain enabled because it strictly avoids SDK work for accepted
Direct results and preserves a repair opportunity for rejected results.
Moving deterministic Core behavior into Direct Path improves both quality and
latency by preventing avoidable escalation.

The next meaningful experiment is a fresh paired run after gateway rate limits
stabilize. It should compare the previous Direct Path, enhanced Direct Path,
and enhanced Hybrid on the same cases. A larger formal run should not start
until the Claude repair path completes a clean smoke without `429` or timeout
contamination.
