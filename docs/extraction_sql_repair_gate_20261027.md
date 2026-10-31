# Conservative SQL Repair Gate

## Verified Defect

The previous interactive repair gate compared an incomplete SQL signature:
selected projections, tables, joins, predicates, grouping and aggregates. It
omitted DISTINCT, outer ordering, LIMIT/OFFSET, set multiplicity and nested
projection changes. Its fingerprint also parsed only the first statement.
Consequently a real correction could be mistaken for a repeated rejected query.
The repair prompt additionally called DISTINCT and ordering universally cosmetic.

Eight executable counterexamples in an in-memory DuckDB database changed either
rows or output column names, yet the frozen gate blocked all eight. The cases
cover duplicate removal, row limits, top-row selection, offset, UNION ALL,
CTE projection, multiple statements and output names. These are generic examples,
not benchmark-specific rules or scorer-derived answers.

PostgreSQL 14 documents that DISTINCT removes duplicate rows, ORDER BY determines
ordering, and LIMIT/OFFSET select a subset of rows:
[SELECT documentation](https://www.postgresql.org/docs/14/sql-select.html).

## Change

`src/tableflow/extraction/core/sql_repair_change.py` compares complete ordered
statement ASTs rather than a whitelist of clauses. Formatting and ordinary
comments do not make a new candidate. Output names and nested expressions are
retained. An AST difference permits an attempt; it does not prove correctness
or semantic difference. Uncertain parsing does not veto a repair.

The agent fingerprint now retains every statement and does not lowercase or
collapse string literals when parsing fails. The existing boolean-filter
canonicalization remains; this is not an SQL-equivalence prover. The bounded
repair call and all caller-owned budgets remain unchanged. The check itself
uses no model calls, rewrites no SQL and chooses no answer.

## Evidence And Limits

- Regression suite: 217 tests and four subtests passed, covering BIRD runtime,
  scoring restoration, public metadata reconciliation and the new SQL gate.
- Read-only audit verified all 140 frozen preparation file hashes.
- At audit time the active BIRD journal contained 30 attempt records and 16
  consecutive same-phase submission pairs following a rejection. None changed
  classification between the old and repaired gate. Internal proposals that
  were never submitted are not observable from these action records.
- Therefore this is a verified latent correctness defect, not an established
  explanation for measured failed tasks or a demonstrated accuracy improvement.
- The running 300-task paired comparison still uses its original frozen source
  snapshots. Neither arm nor its active runtime was changed by this work.

Reproducible zero-model audit:

```powershell
$env:PYTHONPATH='src;packages/tableflow-bench/extraction/src'
.venv\Scripts\python.exe experiments/bird_interact/audit_sql_repair_gate.py `
  --prepared runs/bird_interact_20261027/source_pair_full300_r1 `
  --run-dir runs/bird_interact_20261027/full300_paired_20261027_v4 `
  --output runs/bird_interact_20261027/sql_repair_gate_audit_r1/report.json
```

The report includes frozen source and journal snapshot hashes, executed example
results, and hashed SQL identities for the recorded action-pair audit. It is not
a new benchmark run and does not replace any valid correct or incorrect outcome.
