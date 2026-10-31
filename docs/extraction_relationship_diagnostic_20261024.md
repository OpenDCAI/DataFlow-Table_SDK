# Relationship and grain diagnostic

## What Changed

Added a zero-model counts-only join-prefix observer. It measures at most three
simple INNER/LEFT equijoin edges in one bounded local query, preserving repeated
left rows, composite keys and SQL NULL equality. It reports unsupported or
unverified cases explicitly. Multiplication is not automatically an error and
does not authorize DISTINCT, new filters or arbitrary aggregation.

Added bounded retrieval of caller-owned SQL definitions that co-project
multiple requested role-key fields. This supplies relationship evidence rather
than treating coincidental numeric overlap as a foreign key. A definition's
presence does not certify coverage, uniqueness or business correctness.

The public DBT translator now also accepts literal `partition_by` and
`cluster_by` metadata when translating logical SELECTs. These are physical
layout settings, not row transformations. Dynamic config, hooks and incremental
materialization remain unsupported. This exposed the existing `fact_sales`
definition to the diagnostic without executing a template engine.

No new quality-review strategy has been enabled by default.

## Measured Case and Negative Paid Result

For `analytics_engineering001`, the saved purchase-order fact joins
`purchase_order_details.purchase_order_id = purchase_orders.id`, then joins
`purchase_orders.created_by = orders.employee_id` to find customers.

| Prefix edge | Before | After | Left rows with multiple right matches |
| --- | ---: | ---: | ---: |
| Detail to purchase-order header | 55 | 55 | 0 |
| Creator employee to sales orders | 55 | 248 | 51 |

The second edge has up to 12 right matches per left row. Sharing an employee
does not establish a transaction-level customer relationship. Public source
definitions expose a more specific bridge through order details, but it covers
only 15/55 rows, or 14/55 with product identity. Inventory provides no additional
customer-order links. These are source observations, not gold-derived counts.

One paid repair used the **complete original captured HTTP request**, plus the
measured prefix counts and retrieved public `fact_sales` definition. It had no
retry, no SQL candidate sweep and no historical best-of selection.

The model removed the multiplying join but then assigned
`purchase_orders.created_by` to both `customer_id` and `employee_id`, inventing
an association not justified by the public contract. Both DBT builds succeeded;
the original whole-task score of 0 reproduced, and the repaired whole task also
scored 0. Reducing row multiplication was not a quality improvement.

This negative result rules out default promotion of this feedback-only recipe.
A future repair needs to preserve distinct documented entity roles and treat
missing transaction associations explicitly, rather than satisfying structural
checks by relabeling another entity's identifier. No hardcoded task answer or
guessed customer fill is added to the product.

## Verification and Accounting

- Exactly one model request and one terminal response; no retry or unknown usage.
- Input tokens: 17,302; output tokens: 926.
- Observed account delta: **$0.016140**; remaining snapshot: **$211.390136**.
- Accounting now discovers both dated experiment directories, avoiding omission
  of new attempts merely because they are outside the earlier date's folder.
- Cumulative record: 2,316 starts and 2,316 completions; five historical
  HTTP/unknown events remain explicit. The nonadditive observed account delta
  of $44.845732 is not a per-run invoice or the complete account lifetime cost.
- No fresh cohort run or formal score replacement occurred. Best established
  enhanced result remains 16/62, not an asserted 33% result.
- The combined focused regression suite passed **364 tests**.

Evidence:

- `runs/spider33_20261023/join_repair_prepared_r1/manifest.json`
- `runs/spider33_20261023/join_repair_paid_r1/{terminal,billing,diagnostic_result}.json`
- `runs/spider33_20261023/join_repair_paid_r1_rebuild/rebuild_report.json`
- `runs/spider33_20261022/relationship_bridge_probe_r1/analytics_counts.json`

The broader first-call audit observed four supported tasks and one unverified
logical-binding case. Its one positive multiplication warning was TPCH, where
one-to-many joins can be legitimate. This scope limitation is why neither
warning count nor passing unit tests is presented as a benchmark accuracy gain.

## Next Offline Decision

The public-only coverage audit froze all 62 tasks before reading archived
success labels. Six tasks have schema coverage for every YAML-declared model
whose implementation is missing. Routing those six to their unchanged starting
database and retaining archived enhanced outcomes elsewhere gives a purely
arithmetic counterfactual of 20 correct, 41 incorrect and one unknown. It is
**not executed retrieval, fresh accuracy or evidence that 33% is achieved**.
View safety and exact typed snapshots still need verification.

The F1 static follow-up corrected an initial assumption: the drivers view uses
CURRENT_DATE for driver_current_age, not an insertion timestamp. The bounded
projection-lineage experiment did not establish clock independence for the
dependent views. No SQL-stability guard was relaxed. A separate unchanged
provided-database route preserves original views rather than claiming they are
immutable SQL; see extraction_provided_completion_20261024.md.
