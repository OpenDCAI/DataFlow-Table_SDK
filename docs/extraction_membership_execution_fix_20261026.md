# Membership Execution Dependency Repair

## Observed Defect

The existing membership-role test failed in both the current tree and the
pre-change frozen Pendo product. It was not a stale question cache: the local
role guard proposed exactly one supported SEMI JOIN, but native execution
reported that its right-hand table did not exist.

The execution-only datasource optimization collected SQLGlot selected_sources.
SQLGlot deliberately excludes SEMI/ANTI right-hand operands from that property,
because they do not contribute projected columns. They remain execution
dependencies. Consequently a legitimate membership filter lost its input file.

## Change

Collect each scope's actual references and resolve them through scope.sources.
This preserves CTE/subquery resolution, including CTE names shadowing physical
tables, while including SEMI/ANTI operands. Unresolved/duplicate aliases,
unknown physical relations, dynamic functions and external namespaces retain
the conservative full-source fallback. The SQL itself is never rewritten.

No new model calls, prompt tokens, candidate choices or semantic acceptance
rules are added. Unrelated local files are still skipped. PostgreSQL execution
continues through its existing early-return path.

## Verification

- Before the fix: 9 failed / 35 passed in the expanded scope and existing role
  selection. Five legal join cases failed on missing tables; three dynamic or
  unknown operand cases lost fallback; the original membership-role test failed.
- After the fix: 122 passed across execution scope, role repair, bounded repair,
  output/failure contracts, module handoff and interactive crossbench tests.
- A separate BIRD interaction, evidence-quality and Spider module-adapter
  regression selection passed 222 tests. These are local tests, not a live
  BIRD service run or new benchmark accuracy result.
- Three additional join spellings parsed by SQLGlot are not accepted by this
  installed DuckDB. Tests explicitly require the original ParserException to
  remain unchanged; this repair does not silently transpile unsupported SQL.
- Lightweight saved-SQL replay: 60 executed, 52 matched, zero regressions,
  zero improvements and zero public-column false alarms on correct candidates.
  This is not fresh model generation or held-out accuracy.
- Closed Spider audit: 60 hash-verified summaries, 156 module calls, 149 saved
  final SQL strings, 2 unparsed strings and 2 jobs without summaries. No omitted
  physical SEMI/ANTI operand was found among parsed saved final SQL. Intermediate
  attempts are not fully covered. No Spider rescue or score gain is established.

No HTTP/model/quota calls or official scoring were made for these replays.
The formal result remains 18 confirmed correct out of the fixed 62, with 7
unscored outcomes. This fix alone does not justify another whole-cohort run.

## Evidence

- `src/tableflow/extraction/core/native_engine.py`
- `packages/tableflow-bench/extraction/tests/test_native_execution_scope.py`
- `packages/tableflow-bench/extraction/tests/test_role_bridge.py`
- `runs/spider33_20261026/semi_join_lightweight_replay_r1.json`
- `runs/spider33_20261026/membership_dependency_closed_audit_r1.json`
- `experiments/spider33/audit_execution_membership_dependencies.py`
