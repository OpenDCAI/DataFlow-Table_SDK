# Explicit Output Contracts

`ExtractionEntry.extract` accepts an optional caller-declared `output_contract`.
It makes the constraints visible before generation and validates the final full
result after the native or SDK route, without automatically making more model
requests. Existing callers that omit this argument keep their original behavior.

```python
result = entry.extract(
    question="Return every customer and their original display name",
    datasource_specs=sources,
    output_contract={
        "required_columns": ["customer_id", "display_name"],
        "not_null": ["customer_id", "display_name"],
        "unique": [["customer_id"]],
        "minimum_rows": 1,
    },
    output_contract_mode="enforce",
)
```

Only assert constraints that the caller actually requires. The library does not
infer non-nullability, uniqueness, nonempty results or mandatory outputs from a
table name, a sample, a benchmark label, or arbitrary text in semantic context.
Invalid contracts are rejected before an agent or paid model request is created.
Existing structured or plain-text documentation remains visible to generation.

`observe` attaches diagnostics without changing success. `enforce` changes a
nominal success to failure if the result violates a constraint or cannot be fully
verified. In both modes SQL and returned rows remain unchanged. Failed extraction
errors are preserved rather than replaced by a contract error.

Reports contain names and counts, not example source values. Duplicate-key
reports count all rows in duplicate groups. Compound keys are supported; rows
with any missing key component are ignored by `unique`, so use `not_null` as
well for mandatory keys. NaN/pandas missing sentinels are missing at this public
Python result boundary. This does not emulate every SQL dialect's NaN, collation
or complex-value comparison rules. Unsupported keys are explicitly unverified.
Partial previews cannot pass as full results. Empty results pass universal
non-null/uniqueness assertions unless `minimum_rows` is explicitly positive.

Failure feedback is bounded and tells the caller not to blindly discard rows,
deduplicate, fill NULLs or weaken the contract. A caller may request a focused
query repair inside its EXISTING shared call budget, or report a real conflict
between the contract and available data. No automatic retry, extra allowance,
SQL rewrite, source modification or answer repair is performed by this guard.

For already executed results, `tableflow.extraction.validate_output_contract`
provides the same deterministic zero-model validation as a standalone utility.
Passing these necessary checks does NOT establish correct joins, membership,
formulas or business meaning. Public metadata can itself be inconsistent; treat
it as advisory until the caller explicitly accepts those assertions.

The experimental DBT module adapter accepts caller-supplied
`module_output_contracts={"models/report.sql": {...}}` and
`module_output_contract_mode="observe"` or `"enforce"`. No mapping is supplied
by default. The mapping is external to model action arguments; the agent cannot
weaken it by adding fields to `write_file`. Only the enhanced profile uses this
optional mechanism, with one real public module invocation per requested edit.
Rejected SQL is not written over an existing model. No DBT tests, task IDs or
hidden reference results are automatically converted into authoritative rules.

Offline mocked-model tests verify the gate and caller-directed repair flow, not
Spider accuracy. No improvement over the fixed 16/62 score has yet been measured
for this option, and no paid rollout is authorized by these tests.
