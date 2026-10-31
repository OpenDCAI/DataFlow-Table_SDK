# Declared Logical Inputs

`prepare_logical_inputs` and `inline_logical_inputs` are optional public Extraction
utilities. They preserve caller-provided upstream SQL semantics before a downstream
query is generated. They do not know benchmark names, task IDs, expected scores,
or golden row counts, and they make no model calls.

For example, an existing `customers` relation may mean users who actually placed
an order. Supplying that computed relation to the next step avoids accidentally
reconstructing it from every user with a similarly named identifier.

```python
from tableflow.extraction import (
    ExtractionEntry, prepare_logical_inputs, inline_logical_inputs,
)

definitions = [{
    "name": "customers",
    "sql": "SELECT u.id,u.name FROM users u WHERE EXISTS "
           "(SELECT 1 FROM orders o WHERE o.person_id=u.id)",
}]
inputs = prepare_logical_inputs(
    datasource_specs, definitions, ["customers"], cache_directory=cache_directory,
)
result = ExtractionEntry(...).extract(
    question="List customer names.",
    datasource_specs=inputs["preferred_datasources"],
)
if result["success"] and inputs["status"] == "prepared":
    portable_sql = inline_logical_inputs(
        result["last_sql"], inputs.get("prepared_definitions", []),
    )
```

Input definitions must be explicit read-only SQL over declared local CSV,
Parquet, or explicitly named SQLite inputs. Dependencies may refer to other
definitions. Preparation preserves full rows, duplicates and NULLs, checks the
cache roundtrip and the actual native loader, and limits SQL execution time.
Generated CTE namespaces preserve downstream aliases, local CTE shadowing, output
ordering and limits when the query is compiled back to the original inputs.

The cache directory must remain available while the downstream extraction runs.
It contains intermediate data, not model responses or validated final answers.
The helper does not manage final API cost: normal shared model budgets still apply.

Preparation is deliberately conservative. Ambiguous bindings, cycles, unsupported
templates, external table functions, volatile definitions, timeouts, or native
loader value changes return `status="unsupported"` with all original sources
unchanged. Inspect `reason` and choose the normal route; do not treat fallback as
proof that the requested output is wrong. Explicit input selection is a caller
plan, not an inferred mandatory output contract.

The Spider adapter has a separate opt-in `--module-input-mode logical` translation
for literal public `ref`/`source` definitions. It never evaluates arbitrary Jinja,
executes the caller's proposed downstream SQL as an answer, or reads scoring data
to prepare inputs. The native public Extraction entry still generates the actual
downstream query. Unsupported preparations use the normal input set, and an edit
can request `input_scope="all"`. Default behavior remains unchanged.

Unit tests and zero-model equivalence probes verify supported transformations,
not benchmark accuracy. Quality changes require a separate frozen scored run.

## DBT Relation Variables

The adapter additionally supports a deliberately narrow root-project `var()`
subset: a complete FROM/JOIN relation whose configured string names one relation
or consists entirely of a literal `ref`, `source`, or chained `var` expression.
The root project's own package scope takes precedence over its global values.
This matches the pinned dbt-core 1.9.8 model-runtime behavior, checked against its
[Var implementation](https://github.com/dbt-labs/dbt-core/blob/v1.9.8/core/dbt/context/base.py)
and [VarProvider](https://github.com/dbt-labs/dbt-core/blob/v1.9.8/core/dbt/config/project.py).
This is not a general Jinja engine or a compatibility claim for every DBT release.

No Python expressions, arbitrary macros, environment variables, filters,
control flow, scalar SQL substitutions, qualified package inference, or SQL
fragments from a variable are executed. An unconfigured simple relation default
is accepted, but a template in a default is not recursively rendered. Cycles,
local CTE collisions, ambiguous/truncated metadata and unknown CLI overrides are
explicitly unsupported. Prior `--vars` use keeps variable-based scope unknown;
legitimate DBT options remain available. No CLI values are guessed or silently
overridden to obtain a candidate.

Successful preparations keep the same full-row/native-loader checks and portable
CTE expansion. If logical preparation falls back to all sources, the tool response
now includes `input_scope_warning` with `upstream_scope_verified=false`. That is
not an assertion that the generated answer is wrong, but the caller must not claim
the requested upstream population was verified. Defaults remain unchanged.
