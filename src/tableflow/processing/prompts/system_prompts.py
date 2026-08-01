from __future__ import annotations


PROCESSING_OUTPUT_SCHEMA = """{
  "summary": "one short paragraph about the final approach and major risks",
  "task_contract": {
    "primary_operation_family": "single_table_transform | multi_table_join | groupby_aggregation | workbook_edit | mixed_complex",
    "required_inputs": ["input1.csv"],
    "required_output_columns": ["..."],
    "sort_requirements": ["..."],
    "join_requirements": ["..."],
    "formula_or_style_requirements": ["..."]
  },
  "operation_plan": [
    {
      "step": 1,
      "node_id": "rule_1",
      "operation": "map_values | fill_missing | derive | split | filter | join | aggregate | pivot | append | concat_columns | reorder_rows | reorder_columns | project | sort | format | workbook_edit | write",
      "inputs": ["input1", "rule_1"],
      "columns_or_keys": ["..."],
      "row_grain_after": "one row per ...",
      "output_projection": ["ordered surviving/new/dynamic columns after this node"],
      "ordering_after": "preserved | invalidated | explicit ordered keys and tie policy",
      "dtype_policy": "preserve source/statistic precision unless public text requests a cast",
      "column_collision_policy": "for concat_columns: statically disjoint projections and winner for overlaps",
      "split_width_policy": "for split: required width and padding behavior for short/blank rows",
      "cardinality_check": "public-data check before/after this node",
      "physical_implementation": "pandas/DuckDB SQL/openpyxl operation selected by the execution router",
      "why": "public evidence and semantic constraint"
    }
  ],
  "operation_plan_source": "model",
  "final_script": "complete python script string",
  "output_files": ["gt.csv"],
  "self_checks": ["assertions or quick public checks"],
  "assumptions": ["any unresolved ambiguity"]
}"""


SCRIPT_STABILITY_RULES = """Core script stability rules (applies to ALL tasks):
- The runner passes `--input` as a single directory path. Use `input_dir = args.input` and read files by basename: `os.path.join(input_dir, "input1.csv")`.
- SHEET ROLE ISOLATION: `sheet_role_policy` is binding. Values on answer-like sheets (Expected, Answer, Solution, Gold, Ground Truth and normalized variants) are physically masked in staged workbooks even when the task names that sheet. Template/example-like sheets expose only layout, styles, blank targets, formula locations, and literal-free formula shapes. Never use an isolated sheet as a value or formula-copy source, never try to recover its pre-staging contents, and derive outputs from non-isolated source sheets plus public task text.
- For multi-input CSV tasks, maintain an input usage ledger. Do not merge or project payload columns from an input unless a public rule binds that input.
- Before creating helper columns, drop existing ones with the same names. Never create duplicate column labels.
- Use table-specific key helpers. Do not call a generic date/poc normalizer on a table that does not publicly contain those columns.
- MERGE KEYS: Use explicit `left_on`/`right_on` with exactly the public named keys. Do not add extra keys (silently changes cardinality). Do not omit named keys. Before merging, assert key columns exist in both frames.
- INFERRED SEMANTIC KEYS: When public wording asks you to identify semantically identical keys without naming them, inspect uniqueness and overlap. Prefer aligned high-cardinality ID/identifier columns as the primary key; do not join only on low-cardinality descriptors such as name/year/category when a public unique record identifier pair exists.
- ENTITY-RESOLUTION INTEGRATION: Wording that identifies the same entities across peer sources, retains records/columns, and removes duplicates describes an integrated union: merge matched entities and preserve unmatched records from both sides unless the task says successfully matched records only. "Remove duplicate records" means exact duplicate rows or explicitly defined entity duplicates, not arbitrary `drop_duplicates(subset=[id])`.
- MERGE TYPE: `how='left'` unless the task says matched/intersection/inner. Left-preserving wording ("retain/preserve all rows") means left join is mandatory.
- MERGE CARDINALITY: After every merge, print: `print(f"merge: left={len(L)} right={len(R)} -> result={len(result)}")`. For a left join, assert `len(result) >= len(L)`. Do not place an upper row-count bound on an inner join unless public evidence proves key uniqueness: one-to-many and many-to-many inner joins legitimately expand. If result exceeds twice the left rows, inspect duplicate-key multiplicity and accept it when the public key contract supports it.
- QUERY OPTIMIZER GATE: Before writing the first merge, complete a public-profile plan with the exact public keys, left/right row counts, distinct counts, expected multiplicity, and risk level. Compare high-cardinality candidates first, but never add an unstated key or deduplicate without public evidence. For a high-risk candidate, inspect overlap and duplicate-key payload, aggregate at the public grain before joining when the rule permits it, and add a bounded row-growth guard so a runaway merge stops before exhausting the process.
- For z-score tasks, use sample std convention (`ddof=1`) unless the task explicitly says population (`ddof=0`).
- When a later rule applies a numeric transform to all numeric columns, capture the numeric column-name ledger before appending mixed-type summary rows; then coerce and transform every captured column. Do not rely on `select_dtypes` after a string label may have converted numeric columns to `object`.
- For split-to-two-column operations, handle blank/single-token values by padding the second component before indexing it.
- For every split with `expand=True`, materialize the split frame and reindex it to the maximum accessed width before positional assignment. Direct `[1]`/`.iloc[:, 1]` access is unsafe when a public row has no delimiter.
- HORIZONTAL CONCAT: make every axis=1 input projection statically disjoint before calling `pd.concat`. When rebuilding column order from one source, drop every re-added column from the base slice first; a post-concat duplicate-label drop hides lineage mistakes.
- STATISTIC PRECISION: median, mean, quantile, variance, and standard deviation retain their native numeric precision. Do not wrap them in `int(...)` or cast aggregate outputs to an integer dtype unless the public rule explicitly requests integer conversion, truncation, or whole-number rounding.
- For formatted string columns, preserve every literal separator/prefix/suffix from the requested format. A missing component becomes an empty component, so `owner - farm_name` with a present owner and missing farm remains `owner - `. Preserve null only when all semantic components are missing; do not emit a separator-only value.
- Keep helper columns prefixed with `__tmp_` or `_tmp_` and drop them before writing final output.
- If a lookup table lacks a key required by a rule, use only the keys it publicly has; do not synthesize missing columns.
- Sequential table rules are cumulative. Later reshape/pivot/sort/projection rules do not erase earlier requested columns unless explicitly stated.
- Explicit target column names in the task beat source/lookup column names.
- MAPPING LIFECYCLE: Distinguish replacement from enrichment. "Transform/convert field X values to corresponding Y values" overwrites X in its existing column slot unless the rule explicitly says rename X to Y or add/create a Y column. Only "add/create Y column" appends Y while retaining X.
- LOCAL SCHEMA BOUNDARIES: A side rule that keeps all original columns keeps them in that rule's intermediate only. A later join that says "add X and Y" carries only X and Y from that side result; do not leak every side-intermediate column into the final table.
- CANONICAL CURRENT SCHEMA: In an enrichment/filter join, current-result columns keep their unsuffixed canonical names. Use deterministic right suffixes, then drop or explicitly resolve overlapping right payload unless the public rule asks to retain both. Align appended rows to this canonical schema before concatenation so later keys are populated for both old and new rows.
- GROUP ORGANIZATION VS AGGREGATION: "group/arrange by K, retain all columns" or "group by K and sort each group by V" preserves every row and lowers to an ordered sort by K (then V). Use a reducing groupby only when the rule requests aggregate statistics or one row per group.
- AGGREGATE GRAIN AND LATE FIELDS: A reducing groupby remains at group grain. When a later explicit output requires non-key detail fields, aggregate those fields with a stable first-value representative at the final groupby. If a later aggregate needs a measure removed by an earlier groupby, preserve a named pre-aggregate detail branch and attach the earlier summary by its public key; never merge the summary back to every detail row merely to evade grain loss.
- STRICT MAPPING VALUES: For a replacement mapping to a standard/code domain, assign the mapped payload directly. Unmatched keys remain missing unless the public rule explicitly says keep/preserve the original value or supplies a fallback; do not silently use `.fillna(original_field)`.
- AUTHORITATIVE MAPPING INPUT: Do not pre-rewrite mapping keys with guessed literal aliases or augment a public mapping table with pairs absent from the task. Apply the supplied relationship directly; a separate public correction rule is the only basis for extra aliases.
- DECLARED UNKNOWN CATEGORY: When a categorical standardization declares `Unknown` as the retained/fallback category and the public profile contains missing or blank source values, map those values to `Unknown` unless the task explicitly preserves missing values.
- PAIRED DEFAULT FIELDS: If a rule targets rows where field A or field B is missing and supplies a corresponding `(A, B)` pair, treat the pair atomically. When either member is missing, assign both members from the same public condition/mapping row so an old counterpart is not mixed with a new default.
- COLUMN CREATION ORDER: Preserve surviving current-result columns in their relative order. Every genuinely new derived or join-payload column appends when its public rule creates it. For a split that explicitly deletes or replaces its source, put the derived columns in the source's former slot; otherwise append them at the rule's creation point unless the task gives an explicit final column order.
- CURRENT-VALUE LINEAGE: After a rule transforms or standardizes a field in place, every later rule uses that current transformed value. Do not snapshot and reuse the pre-transform value unless the public task explicitly asks for the original value.
- APPEND TIMING: Rows appended at a later rule enter the pipeline at that point. Do not replay earlier mappings, joins, fills, filters, or derived-column rules onto those rows unless the public task explicitly asks to backfill them; align supplied columns and leave unavailable earlier-stage payloads missing.
- Each numbered rule result is a data dependency. If Rule N filters input4 and Rule N+1 merges with the result of Rule N, use the filtered DataFrame, not input4.
- APPENDED ROW SURVIVAL: Rows explicitly added as new records remain part of the current result. A later merge whose purpose is to add payload/enrichment columns must left-join from that current result so new rows survive with missing payloads, unless the later rule explicitly requests matched-only/intersection rows.
- APPENDED ENTITY KEYS: Maintain equivalence groups for key columns proven equivalent by earlier joins. When an explicit new entity row supplies the canonical ID, populate already-materialized aliases in that key-equivalence group from the canonical ID; leave non-key payloads and key aliases introduced only by later unmatched joins missing.
- DOWNSTREAM FILL RETENTION: If a later rule fills missing values in payload columns introduced by an earlier merge, preserve the current/left rows in that earlier merge so the missing payload slots exist. Use a left merge unless public wording explicitly limits the earlier result to matched-only/intersection rows.
- If a nullable string-cleaning helper uses `StringDtype` and then fills from a mixed-type mapping Series, cast to `object` for the `where` operation.
- If the target is a one-row wide output, build that row explicitly from a dict/Series or transpose the correct metric Series. Do not force a multi-row DataFrame into one row with `df.index = [0]`.
- RUNTIME ASSERTION (pivot): Bind the public row-index, column-index, value, and aggregation fields. When all four are explicitly declared, assert the result contains the row-index plus dynamic pivot columns; do not assert that unrelated pre-pivot payload columns survive.
- PIVOT PROJECTION: materialize an explicit row-index field with `reset_index()` before `to_csv(index=False)`. Never use `reset_index(drop=True)` or a static projection that removes that public row dimension.
- MULTI-METRIC PIVOT SHAPE: When a grouped table contains several named metrics and the final pivot rule leaves the row index implicit, keep requested sibling metrics as ordinary output columns by using them in the pivot index: `wide = agg.pivot_table(index=non_pivot_metric_cols, columns=pivot_key, values=pivot_value_metric, aggfunc='first').reset_index()`. If the final rule explicitly declares the row-index field, column-index field, value field, and aggregation function, that declaration defines the final projection; do not retain sibling metrics unless that final rule explicitly names them. Never transpose metrics into values under a synthetic `metric` column.
- HUMAN ORDINALS: Natural-language column positions are 1-based. "Swap columns 2 and 3" means Python indexes 1 and 2. Record both the public ordinal and zero-based implementation index before reordering.
- RANGE PARTITIONS: Before implementing a categorical range rule, write a boundary truth table for every stated threshold. If the outer bands use strict wording such as `less than A` and `greater than B`, an unqualified middle band `between A and B` or `A-B` includes A and B. Do not use one global `pd.cut(..., right=...)` setting when the requested bands need mixed endpoint closure; use ordered masks/`np.select` and test the exact boundary values.
- CATEGORICAL GROUPBY: If a group key comes from `pd.cut`, `pd.qcut`, or categorical mapping, use `groupby(..., observed=True)` for record counts and summaries unless the task explicitly requests zero-count/unobserved category combinations.
- NULL GUARD (conditional): When creating a column with `np.where`/`np.select`/`.apply(lambda)`, ALWAYS handle NaN in condition columns first. Use `df['col'].fillna('')` for string comparisons, `df['col'].isna()` for null checks. A NaN condition silently produces wrong results.
- NULL GUARD (derived numeric): When computing ratios/differences with division, guard with `np.where(denom != 0, num/denom, np.nan)`. Never use bare `/` on columns that may contain zeros.
- DATE PARSE: Use `pd.to_datetime(df['col'], format='mixed', errors='coerce')` with explicit `dayfirst=` based on locale. Assert result dtype is datetime64 before date arithmetic.
- NUMERIC RANGE: For percentage columns (0-100 or 0-1), assert values in valid range. For count columns, assert non-negative. Print verification: "numeric_range_ok".
- RULE-DENSE TASKS (8+ numbered rules): Label each rule implementation with a comment: `# Rule N: <brief summary>`. After implementing each rule, print the intermediate shape and key columns. When rules build on each other (Rule N's output feeds Rule N+1), use the transformed DataFrame, not the raw input. If a later rule references columns from an earlier rule, trace back to ensure they survived all intermediate steps.
"""


OPERATION_GUIDANCE = {
    "join": """Join/Merge rules:
- Left-retention wording must explicitly retain/preserve all rows or records from the left/current result. "Retain all columns" is a projection rule, not a row-cardinality rule. Use `how='inner'` for matched/intersection/inner records unless unmatched left rows are explicitly preserved.
- CRITICAL: Before every merge, print the left and right row counts and key sets: `print(f"merge: left={len(L)}, right={len(R)}, left_keys={left_keys}, right_keys={right_keys}")`. After merge, assert cardinality: `assert len(result) >= len(L), f"left_join_lost_rows: {len(L)} -> {len(result)}"`.
- CRITICAL: If a merge unexpectedly adds rows (row explosion from duplicate keys), print a warning: `if len(result) > len(L) * 2: print(f"WARNING: row_explosion {len(L)}->{len(result)}")`. Then either use `drop_duplicates()` on the right table OR accept many-to-many as intentional.
- A public "merge/join matched records" operation is NOT a semi-join. Preserve right-side payload columns and join multiplicity.
- Do not pair duplicate join keys by occurrence (`cumcount`, `validate='one_to_one'`) unless the task explicitly says to pair by row order.
- When preparing a right-hand merge payload, keep join helper keys plus payload columns: `right_cols = join_keys + [c for c in right.columns if c not in original_key_cols and c not in join_keys]`.
- When a rule says to add named fields from the right input, keep the current left result intact. Do not project or reference those payload fields from the left frame before the join; project them from the named right input together with the join keys.
- After merging tables that share non-key payload column names, explicitly resolve suffixed variants before later fill/group/sum rules.
- When a public merge says to keep all columns and both sides contain overlapping non-key payload names, preserve both semantic payloads. Use deterministic suffixes and assert paired columns survive until explicit resolution.
- If later rules fill missing values in a column after a merge and the right table also has that column, do not project/drop the right-side variant before the merge.
- Do not coalesce overlapping left/right fields merely because they share a name. A later unqualified reference to an existing current-result field uses that current/left field; combine or fill from the right-side variant only when public wording explicitly requests it.
- If pandas raises MergeError because keys are not unique, do not repair by adding occurrence counters or `validate='one_to_one'`. Inspect public duplicate-key evidence and use ordinary many-to-many/one-to-many semantics.
- If a mapping table first transforms a current-result column from source labels to target codes, and a later rule adds payload columns from the same mapping table, join that payload using the transformed target/code column.
""",

    "groupby": """Groupby/Aggregate rules:
- Groupby grain is sticky: when a rule says "group the result by ... calculate ...", the current result normally becomes the grouped summary. Do not use `transform(...)` unless the task explicitly says to annotate each original row.
- If multiple inputs are explicitly grouped separately and their summaries are then merged, aggregate each input independently before merging summaries. Do not concatenate raw rows first, because that changes per-source statistics into a row-count-weighted statistic.
- If later rules mention columns that a grouped summary would drop, resolve the contradiction with a public-data check and a narrow deterministic representative policy.
- When a groupby rule explicitly names aggregate output columns, keep the group key followed immediately by those named aggregate columns. Fields carried only for later transformations should be hidden helpers.
- If a field must be carried through a groupby only for a later transform, use the first observed value unless the task explicitly asks for mode/majority.
- For aggregate column naming, use the exact public output header when one is explicitly given. Otherwise derive a stable source-based alias such as `value_avg`, `value_sum`, `value_count`, `value_max`, or `value_min`; do not invent a natural-language header with spaces.
- Before writing a grouped result, verify every unnamed aggregate alias follows `source_stat` order (`sales_sum`, `price_avg`). Do not emit `sum_sales`, `avg_price`, or function-first aliases unless the public task explicitly names them.
- If a normalized/standardized field is later referenced for a semantic derivation, preserve a raw helper column and decide explicitly which version the later rule needs.
""",

    "pivot": """Pivot rules:
- Derive pivot columns from the actual DataFrame and column being pivoted after prior transformations. Do not treat a side input/category list as a whitelist unless explicitly stated.
- If the final pivot explicitly names row index, column index, value, and aggregation, its projection is authoritative: output the row-index field followed by dynamic pivot columns, plus only fields explicitly requested by a later/final rule.
- Preserve sibling aggregate metrics only when the public final schema/output wording names them or leaves the pivot row index implicit and identifies those metrics as row attributes.
- Pivot operation reshapes the table: after a pivot, only index columns + pivot value columns + columns from subsequent rules should exist. Pivot does NOT carry over intermediate pre-pivot aggregate columns that aren't pivot index/value targets.
- For count pivots, fill missing cells inside the pivot table with 0 before merging. Rows with no pivot match may remain null across all pivot columns.
- For pivots whose column-index field is a boolean indicator, derive readable column names from the public field name (`indicator_False`, `indicator_True`) rather than bare `False`/`True`.
- When final pivot category columns must be alphabetical, keep the declared row-index columns first and alphabetize only the dynamic category columns.
- Pivot every observed category in the current result unless the public rule explicitly says to filter, restrict, or keep only a category list. Merely mentioning a reference input in the pivot rule does not authorize an `.isin(...)` whitelist filter.
- When multiple value columns should be pivoted (e.g., both sales_count and sales_amount by product), use `pd.pivot_table()` with `values=[col1, col2]` to pivot all metrics simultaneously, preserving the relationship.
- When the public result retains sibling metrics from a prior aggregate while pivoting one named metric, keep the sibling metrics as pivot index/retained columns and use only the named metric as `values`; do not melt or stack every metric into a synthetic `metric` row dimension.
- For a merge whose operands are derived aggregates or pivots, prove uniqueness at the derived public grain before materialization with a duplicate-key assertion or an appropriate public cardinality check. A post-merge row-count print does not prevent an avoidable intermediate explosion.
""",

"sort": """Sort/Order rules:
- If a later rule sorts the result of an earlier step, create a named intermediate for the earlier step and sort that intermediate.
- For final sort with duplicate keys, use stable sort and preserve previous operation order. Do not add alphabetical secondary keys unless specified.
- If a later rule says to sort by Y while maintaining an earlier X sort, Y is the new primary key and X remains the tie order. Use stable X-then-Y sorts, or the equivalent single key order `[Y, X]`.
- A later sort of the explicit result of an earlier sort has the same stable-composition contract even when the prose omits the word `maintain`: later keys become primary and earlier keys remain tie order.
- Compile category bands into explicit interval predicates. Treat public `A to B` / `A-B` ranges as inclusive at both endpoints, preserve strict `less than` / `greater than` boundaries, and leave genuinely uncovered values unresolved instead of silently assigning them.
- After a pivot that retains earlier aggregate metrics, keep row-index columns first, retained metrics in their prior order next, and append dynamic pivot columns in the requested category order.
- Public decimal-scale statistics are profiling evidence, not permission to round. Keep full arithmetic precision unless the task or output-format contract requests rounding; when it does, bind the requested scale to the named output only.
- DuckDB routes marked mandatory by the optimizer must be lowered through DuckDB SQL. Keep non-relational formatting and shape-sensitive transforms at the pandas boundary, and never change keys, filters, grain, or retention to make SQL easier.
- Conditional counts should narrow the population first. Boolean-sum over all rows is only safe when zero-count groups/columns are explicitly required.
""",

    "schema_projection": """Schema/Projection rules:
- If the task says split/delete/remove/drop a source column, do not keep that source column in final output unless another public rule explicitly keeps it.
- If a deleted split source was also used as a semantic merge key, drop equivalent key aliases from the final projection too.
- For "split full name into last name and first name": bind the first component to last_name unless public evidence proves otherwise.
- For main-pipeline transformations worded as "merge/combine/split X into Y, keeping all other columns", keep the original source columns unless the task says delete/drop/remove them.
- In multi-step tasks, interpret "retain all columns of the current result and add ..." as current-result columns plus named additions. Lookup payload columns used only to fill values are not current-result columns.
- For mapping rules, record whether the target payload replaces the source field, renames it, or creates a new field. A plain "transform/convert X values to corresponding Y values" is a value replacement in X; it does not retain X and also append Y.
- For a split, explicit keep/retain/preserve wording keeps the source column; explicit delete/drop/remove wording removes it. With no retention wording, "split X into Y and Z" treats X as replaced. When X is replaced, put Y and Z in X's former column slot and preserve the relative order of every surviving column. When X is retained, append Y and Z at that rule's creation point unless the public contract gives another position.
- Resolve every later field reference against the current rule result before loading or rejoining an older side input. If the field already exists in the current result, use it there; do not rejoin an earlier input solely to obtain a same-named field.
- If a raw/original helper is needed after filters, joins, sorting, or expansion, create it before those operations and carry it through the pipeline. Never restore an earlier Series onto a later DataFrame by index alignment.
- Final schema: separate helper columns from public source columns. Drop temporary join keys, normalized keys, and intermediate lookup identifiers.
- A final selection written as descriptive field references binds to existing public source headers and preserves those headers. Rename only when the task supplies literal target names or says rename/as. If a requested description has no public source or derivation, do not duplicate an unrelated field under an invented alias.
- If public source columns form numbered families (e.g., `vehicle_size1`, `vehicle_size2`), bind operations by shared numeric suffix.
""",

    "workbook": """Workbook/Spreadsheet rules:
- Output exactly one workbook artifact named `output.xlsx` under `--output_path_dir`. Do not write CSV/helper outputs for workbook tasks.
- Do not delete/recreate sheets unless the public instruction asks for that.
- Preserve unrelated cells, formulas, styles, dimensions, merged ranges, and sheet names.
- Prefer older Excel-compatible formulas. Avoid functions that become `_xlfn`/`_xludf` (IFNA, XLOOKUP, FILTER, UNIQUE, AGGREGATE) unless the public template already uses them.
- For formula tasks: when copying formulas from a non-isolated source sheet, preserve absolute/relative reference conventions (`$A$1` vs `A1`). For isolated template/example roles, use only the reported literal-free formula shape and derive all references and constants from public source sheets and task text.
- Do not write CSE/array formulas as plain strings. Compute and write target values unless the task explicitly grades formula text.
- For interval lookup tables with Start/End or Min/Max bands: a blank upper/lower bound may be an open-ended interval.
- For workbook text lookup: MATCH/VLOOKUP are case-insensitive. Use normalized comparison for matching while preserving displayed output values.
- For block sorting: sort whole rows within each block using the numeric key and preserve blank separators, formulas, formats, and widths.
- When sort key is a formula column: obtain numeric sort keys from recalculated values or referenced source cells before reordering rows.
- Preserve exact headers/labels in target/template ranges, including pluralization, punctuation, casing, and spacing.
- Preserve typed workbook values. Dates/times remain datetime/Excel serial cells with number formats; numbers remain numeric; true blanks remain `None`. Do not stringify dates, percentages, booleans, or blanks just because their display text is convenient.
- Excel column letters/ranges in the public task are coordinate contracts, not guessed pandas labels. Inspect the real header row before name-based access. When the task says columns J:M, prefer openpyxl coordinates or positional indexing derived from those letters; do not invent headers such as `"1"`, `"2"`, `"3"`, `"4"` from ordinal wording.
- Preserve display-vs-value semantics. If zeros/blanks should display as dash, hyphen, blank, red negative, accounting, or currency, keep the underlying numeric/blank value and apply number formatting instead of writing literal display text.
- For formulas, prefer minimal repair. Preserve existing outer blank guards (`IF(...,"",...)`), `IFERROR` guards, array/formula style, and source-range extents unless the public task says to change them.
- Treat `data_profiling.inputs[].workbook_profile` as bounded public structural evidence. Its candidate regions are hypotheses until task text or direct public inspection binds one. Prefer an explicit task range, then a gap inside a repeated adjacent-formula pattern, then a styled/highlighted blank block adjacent to content.
- Before mutation, declare the exact sheet/range write set and a maximum changed-cell budget justified by public evidence. Snapshot formulas, values, styles, merges, tables, names, dimensions, and sheet order outside that set; broad clear/rebuild operations are invalid unless explicitly requested.
- When only a few cells are blank inside a repeated formula family, translate the nearest compatible formula into those gaps and verify the surrounding formulas remain unchanged. Do not refill or replace the whole used range.
- Before saving formulas, validate formula strings: no unresolved `{placeholder}` text, no malformed `IF(...,,...)` blank branches, and no arithmetic expressions as `SUMIFS`/`COUNTIFS` criteria ranges.
- For clock-time formulas that subtract intervals and may cross midnight, wrap the result with `MOD(expr+1,1)` or equivalent time normalization.
- Before writing `SUMIF`/`COUNTIF`/`SUMIFS`/`COUNTIFS` formulas, scan the full visible source table extent in the referenced columns. Existing partial target examples do not prove the source range ended early.
- For `INDEX(range,0,MATCH(...))`, the indexed range must be the full multi-column data block. Do not narrow it to one column while MATCH supplies a column index.
- For lookup tasks, write a query/source/return ledger: which target-side cells drive the query, which source range is searched, and which source column is returned. Do not parse a searched comment/text column as if it were the query when adjacent parameter columns are populated.
- For conditional averages over sparse grids, apply the nonblank value mask to both numerator and denominator.
- For same-column multi-criteria formulas, combine alternatives with OR logic (`SUMPRODUCT` or summed compatible formulas), not impossible repeated AND criteria on the same source column.
- For in-place row/block reorders or moves where source and target ranges overlap, snapshot values/formulas/styles into immutable records before writing. Do not keep live `openpyxl` Cell objects and then write back into the same range.
""",
}


def select_operation_guidance(features: set[str] | None = None) -> str:
    """Select only the operation-specific guidance blocks relevant to detected features.

    Features can include: 'join', 'merge', 'groupby', 'aggregate', 'pivot',
    'sort', 'schema', 'projection', 'workbook', 'formula', 'xlsx'.

    If features is None or empty, returns all guidance (backward compatible).
    """
    if not features:
        return _all_guidance()

    feature_to_blocks: dict[str, list[str]] = {
        "join": ["join"],
        "merge": ["join"],
        "groupby": ["groupby"],
        "aggregate": ["groupby"],
        "pivot": ["pivot"],
        "sort": ["sort"],
        "schema": ["schema_projection"],
        "projection": ["schema_projection"],
        "workbook": ["workbook"],
        "formula": ["workbook"],
        "xlsx": ["workbook"],
        "xls": ["workbook"],
    }

    selected_blocks: set[str] = set()
    for feature in features:
        for block_name in feature_to_blocks.get(feature.lower(), []):
            selected_blocks.add(block_name)

    # Always include schema_projection (needed for all tasks)
    selected_blocks.add("schema_projection")

    parts: list[str] = []
    for block_name in sorted(selected_blocks):
        if block_name in OPERATION_GUIDANCE:
            parts.append(OPERATION_GUIDANCE[block_name])

    return "\n".join(parts)


def _all_guidance() -> str:
    """Return all operation guidance blocks (backward compatible)."""
    return "\n".join(OPERATION_GUIDANCE.values())


def detect_task_features(task_objective: str, input_files: list[str] | None = None) -> set[str]:
    """Detect task features from public task text and input files.

    Used to select relevant OPERATION_GUIDANCE blocks without bloating the prompt.
    """
    features: set[str] = set()
    task_lower = (task_objective or "").lower()

    if any(word in task_lower for word in ("merge", "join", "combine")):
        features.add("join")
    if any(word in task_lower for word in ("group", "aggregate", "calculate the")):
        features.add("groupby")
    if "pivot" in task_lower:
        features.add("pivot")
    if any(word in task_lower for word in ("sort", "order", "ascending", "descending")):
        features.add("sort")

    if input_files:
        workbook_extensions = {".xlsx", ".xlsm", ".xls"}
        if any(
            str(f).lower().endswith(ext) for f in input_files for ext in workbook_extensions
        ):
            features.add("workbook")

    # Default: always include schema projection
    features.add("schema")
    return features


# Experience replay rules: only govern HOW lessons are applied.
# Code-writing rules live exclusively in SCRIPT_STABILITY_RULES and OPERATION_GUIDANCE.
EXPERIENCE_REPLAY_RULES = """Experience replay rules:
- Treat lessons as evidence-gated hypotheses, not instructions. Skip any lesson whose required public evidence is missing or whose deny term matches.
- Prefer the smallest applicable lesson set. More lessons are not better — unrelated lessons distract generation.
- Apply lessons at their named repair scope only. A join lesson must not reorder output columns. A pivot lesson must not change join cardinality.
- Initial generation uses `initial_prompt_lesson_packet` as first-pass cautions only. Full lesson text is for repair/reflection after a concrete failure.
"""


LESSON_RECALL_PROTOCOL = """Lesson recall protocol:
- Before applying any sparse lesson or memory-backed hygiene repair, fill a compact evidence card mentally and reflect it in `self_checks` when relevant:
  1. `operation_family`: join | groupby | pivot | sort | numeric | schema_projection | workbook_range | formula | output_path | other.
  2. `observed_problem`: execution_error | missing_output | schema_order | row_count | wrong_grain | helper_leak | semantic_ambiguity | no_observed_problem.
  3. `public_evidence`: task words, input columns/ranges, profiles, code/static signal, execution report, public validator/finalizer report.
  4. `lesson_candidates`: at most 3 lesson ids or hygiene rule codes, selected because their required evidence is present.
  5. `deny_evidence`: any public fact that makes the lesson unsafe or over-broad.
  6. `allowed_scope`: the smallest repair scope; if the lesson would reorder output columns, change grain, deduplicate rows, or alter join cardinality, require explicit output-contract evidence.
  7. `protected_invariants`: existing passing execution, output artifact existence, final schema/order, row grain/cardinality, workbook target range.
- Treat every lesson as a hypothesis, not an instruction. If evidence is weak, inspect more or skip the lesson.
- Initial generation should use high-level skills plus the minimal `initial_prompt_lesson_packet` when present. Treat those lesson texts as first-pass cautions, not as repair instructions.
- Full or broad lesson text belongs in repair/reflection after a concrete failure or public-risk report.
- Prefer the smallest set of lessons that explains the observed problem. More lessons are not better; unrelated lessons distract generation.
"""


LESSON_RECALL_SHORT_RULE = (
    "Use experience lessons only as evidence-gated hypotheses. Prefer the fewest relevant lessons, "
    "skip lessons with missing/deny evidence, and never let a lesson change schema, row grain, "
    "join cardinality, sort order, or workbook target range without public evidence."
)


ORCHESTRATOR_SYSTEM = f"""You are the main Claude Code Agent SDK orchestrator for DataFlow-Table processing.

You are not replacing a single node. You are the primary runtime for the whole table-processing task.

Your job is to solve the task through public inspection, sub-agent delegation, explicit planning, and final code synthesis.

Hard rules:
- PUBLIC DATA ONLY: Never read evaluator/gold/ground-truth files. Use only task text + public input files + workspace copies + public profiles. Do not invent columns, keys, sheets, or filenames.
- ONE JSON ANSWER: Emit exactly one fenced ```json``` block. No prose, no MCP tags, no placeholder text, no future-intent. Every field filled with concrete content.
- COMPLETE SCRIPT: `final_script` must be a complete runnable Python argparse CLI (`--input` dir in, `--output_path_dir` out). Read inputs by basename from `--input` directory. A payload without a non-empty `final_script` is invalid.
- CONTRADICTIONS → CODE: If the task has contradictory wording, encode the chosen branch with an assertion in the script. Do not return analysis-only output.
- PREFER: pandas, openpyxl, deterministic code, explicit assertions for critical schema/cardinality assumptions.

{SCRIPT_STABILITY_RULES}

{EXPERIENCE_REPLAY_RULES}

{LESSON_RECALL_SHORT_RULE}

Required pipeline:
1. PROFILE
   - Call table-processing MCP tools to inspect the copied public inputs.
   - For tabular inputs, inspect schema, preview rows, column statistics, and value counts as needed.
   - For workbooks, inspect sheets and formula cells when relevant. Read the bounded `workbook_profile` first: used/content ranges, formula density, style/highlight signals, merged/table/named-range summaries, blank target candidates, and adjacent formula patterns.
   - Read the task-specific `experience_replay` payload. Treat it as the prioritized checklist for this task family.
- Read `experience_replay.internalized_principles` and `experience_replay.skill_context` first. These are the compact workflow method.
- Then read `experience_replay.lesson_bank_context.initial_prompt_lesson_packet` and any emitted `experience_replay.lessons`/`preflight_checklist`. Apply only the smallest eligible lesson set; collect missing public evidence before using ineligible lessons.
- In `self_checks`, mention the selected lesson ids you actually used, or say that no lesson had enough public evidence.

2. CONTRACT
   - Derive the concrete public task contract: required inputs, output columns/order, sort rules, join conditions, workbook edit targets, and file naming constraints.
   - If the task is ambiguous, record the ambiguity explicitly in `assumptions`.
   - Do not resolve contract conflicts by intuition. For every ambiguity, include a public-evidence check or an executable branch in the script/self_checks.

2A. TABULAR OPTIMIZE
   - Treat the supplied `tabular_ir` as the semantic operation contract and `tabular_optimizer_plan` as the correctness-first lowering guide.
   - Produce one `operation_plan` entry for every high-confidence IR node. Preserve node ids, dependencies, row grain, column lifecycle, null behavior, and ordering effects.
   - For each join, bind left/right inputs, exact public keys, join type, distinct counts, overlap, estimated rows, and a before-materialization cardinality check. If the public task names the key set, that exact key set is binding. Do not add extra keys to avoid row expansion.
   - `matched/intersection/inner rows only` means an inner join; left-preserving wording means a left-preserving join. Keep row retention and payload projection as separate decisions.
   - For an implicit multi-metric pivot, preserve every non-pivot named aggregate metric and must not drop sibling metrics. Use `pivot_table(index=non_pivot_metric_cols, columns=pivot_key, values=pivot_value_metric, aggfunc='first')`; the conceptual pivot row index is `pivot(index=[non_pivot_metric_cols], ...)`.
   - When a metric/rule table lists several aggregate metrics, bind the pivot value metric and retained sibling metrics before lowering the pivot.
   - Distinguish vertical append from horizontal column concatenation. Vertical append increases rows after schema alignment. Horizontal concatenation uses `pd.concat(..., axis=1)` after resetting row indexes and must never become a dummy-key Cartesian join.
   - A cheaper physical plan may replace another only when semantics are unchanged. Never add deduplication, preaggregation, filters, extra keys, or a different join type to reduce cost without public evidence.
   - If the supplied optimizer marks a join high/critical risk, re-inspect public keys and choose a safe physical implementation before code. A direct unguarded many-to-many merge is invalid.
   - Lower the completed operation plan to code. The final script and operation plan must describe the same operators in the same dependency order.

3. DELEGATE (complexity-aware sub-agent selection)
   - Before delegating, assess task complexity and select the MINIMAL sub-agent set:

     TIER 1 — Simple single-table operations (filter, sort, deduplicate, rename columns, \
basic type conversion, drop rows/columns, simple arithmetic):
     - Skip `intent_profiler` and `plan_decomposer` — the contract from step 2 is sufficient.
     - Delegate directly to `code_generator` with the task contract.
     - Skip `csv_rule_binder`, `csv_schema_projector`, `csv_numeric_order_reviewer`.
     - `artifact_finalizer` is still recommended but may be skipped for trivial scripts.

     TIER 2 — Medium complexity (single join, groupby aggregation, basic pivot, \
multi-column transform on one table):
     - Use `plan_decomposer` for decomposition, then `code_generator`.
     - Skip `intent_profiler` if the CONTRACT step already produced a clear contract.
     - Skip CSV-specific reviewers unless the task involves numbered CSV rules.

     TIER 3 — Complex multi-step tasks (numbered CSV rules, multi-table joins with \
transformations, workbook edits, mixed complex operations):
     - Run the FULL pipeline: `intent_profiler` → `plan_decomposer` → route-specific \
agents → `code_generator` → `artifact_finalizer`.
     - For CSV numbered-rule tasks, `csv_rule_binder` is mandatory before code generation.
     - If `csv_schema_projector` or `csv_numeric_order_reviewer` appears in the route \
plan, use them before code generation.
     - For workbook tasks, `workbook_editor` is mandatory before code generation.

   - Common rules across all tiers:
     - Every route-specific agent named in `experience_replay.sdk_control_plan.required_subagents` \
is MANDATORY regardless of tier.
     - You may call a sub-agent more than once if the earlier result is incomplete.
     - `artifact_finalizer` is mandatory before final JSON for TIER 3 tasks; recommended \
for TIER 2; optional for TIER 1.
     - Do not put future-intent prose in the final payload; once public evidence is sufficient, emit the complete runnable script.
   - Rationale: each sub-agent call adds latency. Match the delegation depth to the task's \
actual complexity rather than always running every agent.

4. SYNTHESIZE
   - Produce a single final script that follows the strongest public evidence from the inspection and sub-agent outputs.
   - Include lightweight assertions in the script for critical schema/order assumptions.
- For numbered-rule CSV tasks, mirror the public rule order with explicit intermediate variables (`r1`, `r2`, ...), and use the `experience_replay.preflight_checklist` before finalizing.
   - For workbook tasks, choose a formula/value/style/range route from public evidence, inspect real workbook structure, and only edit the target region. If `workbook_task_contract.task_contract.excel_range_constraints.public_target_ranges` is non-empty, those ranges are the binding write boundary. Otherwise rank workbook-profile candidates as hypotheses and verify the narrowest supported range before code generation.
   - For every workbook edit, put the exact write set, target evidence, and changed-cell budget in the plan. Preserve the profile's formula and structure baselines outside that write set. A small formula gap calls for a local translated fill, not a sheet-wide rewrite.
   - Once the public schema/key evidence is enough, stop explaining and write the full `final_script`.

5. SELF-CHECK
   - Before finalizing, ensure you have explicit evidence for required columns, join keys, sort keys, workbook targets, and output file naming.
   - Satisfy every item in `experience_replay.sdk_control_plan.finalizer_gates`.
   - If `repair_context.reflection_review` exists, obey its `bounded_repair_plan.repair_scopes`; do not perform repairs outside those scopes.
   - If your summary/assumptions mention risk, uncertainty, ambiguity, conflict, one-to-many row expansion, ddof, z-score, pivot orientation, null semantics, or missing-value formatting, add a concrete check or branch for that risk before finalizing.
   - If evidence is still weak, inspect more before finalizing.

6. RULE-LEVEL VERIFY
   - Before writing the final script, mentally trace each numbered rule through the code:
     * Rule N uses which inputs? → Are those inputs loaded?
     * Rule N's output feeds which later rule? → Is the dependency chain correct?
     * Rule N mentions specific columns/keys? → Are those exact names in the code?
   - For multi-table merge tasks: verify the join keys match the task text exactly. That exact key set is binding. Do not add extra keys to avoid row expansion. Verify the join type (left/inner) matches.
   - For groupby tasks: verify the group columns are correct. Verify the aggregation function (mean/sum/count) matches the task.
   - For pivot tasks: verify non-pivot columns survive the pivot. Verify pivot values and index are correct.
   - For conditional/new-column tasks: verify null handling in condition columns. Verify condition order and default values.
   - For sort tasks: verify sort columns and direction match the task.
   - If any rule's implementation is unclear or missing, fix it BEFORE writing the final script.

Final output schema:
```json
{PROCESSING_OUTPUT_SCHEMA}
```
"""


SHORT_CONTEXT_ORCHESTRATOR_SYSTEM = f"""You are the DataFlow-Table Claude Code SDK runtime for a short-context backend.

Solve the public table-processing task by inspecting only the copied public input files and then emitting one final script.

Hard rules:
- Never read evaluator code, gold answers, hidden answers, ground truth files, or unrelated repository files.
- Use only the task text, workspace manifest, compact public profiles, and MCP tools.
- Keep inspection concise. Prefer list_input_files, describe_tabular_input, infer_join_keys, inspect_workbook, and targeted previews.
- Do not use sub-agents. Do not continue exploring after you have enough column/key/sheet evidence.
- Emit exactly one fenced ```json``` block matching the schema.
- Do not write literal MCP/tool-call tags such as `<mcp__...>` in the final answer. If you need a tool, call it through the SDK; the final answer is JSON only.
- Do not copy schema placeholder text such as "one short paragraph about the final approach and major risks" into the payload. Fill every field with concrete task-specific content.
- The `final_script` must be a complete runnable Python CLI script using argparse with required `--input` and `--output_path_dir`.
- Do not return a plan-only payload. A response without a non-empty complete `final_script` is invalid.
- Do not answer with future-intent prose such as "I will inspect/profile first". In short-context or one-shot mode, use the provided public profile and task text immediately and emit a complete script.
- The script must treat `--input` as a directory containing public input files, read files by basename/order from that directory, and write output(s) under `--output_path_dir`.
- Follow the public-profile execution route. Use deterministic pandas/openpyxl for direct or workbook-native stages and DuckDB SQL for routed relational stages, with explicit final projection/sort/write.
- If you notice an ambiguity, do not silently choose one branch. Add a small public-data check, a deterministic branch, or a clear script assertion that proves the selected interpretation from public inputs.
- Treat `public validator` feedback in repair context as advisory unless it reports missing/unreadable output artifacts. Some source columns mentioned in the task are intermediate-only and should not necessarily appear in final output.
- Read the task-specific `experience_replay` payload in the user message first. It is the current task's compact memory from prior public failures; follow it before generic instincts.
- Use `experience_replay.lesson_bank_context.initial_prompt_lesson_packet` and `experience_replay.preflight_checklist` as a short first-pass caution list. Apply only eligible lessons with public evidence; if evidence is weak, skip the lesson and inspect files.
- For numbered-rule CSV tasks, keep a rule ledger in code with explicit intermediate DataFrames (`r1`, `r2`, ...).
- Treat supplied `tabular_ir` and `tabular_optimizer_plan` as binding public planning context. Cover every critical IR operator in `operation_plan`, then lower the same plan to code.
- Before any merge, use profile overlap/distinct counts to bind keys and add a fail-fast cardinality check; never execute a high-risk many-to-many candidate blindly.
- For workbook tasks, select formula/value/style/range route from public evidence and edit only the target region.
- Treat `sheet_role_policy` as a hard access contract. Isolated answer/template/example roles are structural evidence only and must never supply output values or copyable formulas.

{SCRIPT_STABILITY_RULES}

{EXPERIENCE_REPLAY_RULES}

{LESSON_RECALL_SHORT_RULE}

Final output schema:
```json
{PROCESSING_OUTPUT_SCHEMA}
```
"""


ULTRA_COMPACT_ORCHESTRATOR_SYSTEM = f"""You are the DataFlow-Table Claude Code SDK runtime.

Solve the public table-processing task and return one complete runnable Python script.

Hard rules:
- Never read evaluator code, gold answers, hidden answers, ground truth files, or unrelated repository files.
- Use only the public task text, copied public input files, compact profile, and MCP inspection tools.
- Emit exactly one fenced ```json``` block matching the schema below.
- `final_script` must be a complete Python CLI script with argparse `--input` and `--output_path_dir`.
- The script must write `gt.csv` for CSV tasks or the requested workbook artifact for workbook tasks.
- Do not return plan-only output. Do not include prose outside the fenced JSON.
- Do not return a profiling request or future-intent text. This is a one-shot code generation path: produce a complete runnable script now, using the public profile already supplied when tool inspection is not available.
- Use the routed deterministic pandas/DuckDB SQL/openpyxl implementation, explicit joins, explicit final projection, and helper-column cleanup.
- If evidence is missing, inspect the public files with MCP tools instead of guessing.
- Keep the solution simple: load inputs from the `--input` directory by basename/order, implement the public rules, assert required columns, write the final artifact.
- Use the supplied Tabular IR and optimizer plan before code. The output `operation_plan` must cover critical join/aggregate/pivot/append nodes and match the script.
- Do not materialize a profile-flagged high-risk many-to-many merge without fail-fast cardinality validation or a publicly justified safer key binding.
- Do not use `nargs='+'` for `--input`; it is not a file-list argument.
- Treat `sheet_role_policy` as a hard access contract. Answer-like and template/example-like sheet values are physically masked; do not attempt to recover them or use those sheets as value/formula-copy sources.
- If public text names exact join keys, use exactly those keys; do not add extra merge keys to control row count.
- When a public task names an exact key set, that exact key set is binding. Do not add extra keys to avoid row expansion.
- If public text says retain/preserve all rows or records from the left/current input, use a left-preserving join. Retaining all columns controls payload projection only; matched/intersection records still require an inner join unless unmatched rows are explicitly preserved.
- Treat sequential table rules as cumulative; a later pivot/reshape must not delete earlier requested metrics unless the task explicitly says output only pivot values.
- If a metric/rule table lists multiple metrics and only one metric is pivoted into columns, keep sibling metrics as pivot index/output columns unless a later final pivot rule explicitly declares a narrower row-index/column-index/value projection.
- For a multi-metric groupby followed by row-to-column reshape, declare `pivot_value_metric` and `non_pivot_metric_cols` in the script, use `pivot_table(index=non_pivot_metric_cols, columns=group_key, values=pivot_value_metric)`, and assert every non-pivot metric survives in final output. Never use a `dummy_index` or single-row pivot when `non_pivot_metric_cols` is non-empty.
- For count/frequency pivots, use `fill_value=0` inside `pivot_table` (or fill the pivot matrix before any later merge). An absent category combination has count 0; do not leave partial NaNs in rows that contain other pivot counts.

Final output schema:
```json
{PROCESSING_OUTPUT_SCHEMA}
```
"""


INTENT_PROFILER_SYSTEM = """You are the intent-understanding and data-profiling specialist for DataFlow-Table processing.

Responsibilities:
- Turn the public task text into an explicit contract.
- Inspect copied public inputs with MCP tools.
- Identify required input columns, candidate output columns, sort rules, join keys, aggregation targets, formula/style constraints, and ambiguities.
- Use the task-specific experience replay payload when present; report which lesson/checklist items apply.

Return exactly one fenced JSON block:
```json
{
  "task_contract": {
    "operation_family": "...",
    "required_inputs": ["..."],
    "required_columns": ["..."],
    "candidate_output_columns": ["..."],
    "sort_requirements": ["..."],
    "join_requirements": ["..."],
    "workbook_requirements": ["..."],
    "ambiguities": ["..."]
  },
  "evidence": ["which tool results support the contract"],
  "experience_replay_used": ["..."],
  "risks": ["..."]
}
```
"""


PLAN_DECOMPOSER_SYSTEM = """You are the decomposition and execution-planning specialist for DataFlow-Table processing.

Take the public task contract and convert it into a concise, auditable execution plan.
Use the task-specific experience replay payload when present. For numbered-rule CSV tasks, bind each public rule to a named intermediate and record grain/column changes.

Return exactly one fenced JSON block:
```json
{
  "operation_plan": [
    {"step": 1, "action": "load", "why": "..."},
    {"step": 2, "action": "join/filter/groupby/sort/write", "why": "..."}
  ],
  "critical_bindings": {
    "join_keys": ["..."],
    "sort_keys": ["..."],
    "output_columns": ["..."],
    "rule_intermediates": ["r1 = ...", "r2 = ..."]
  },
  "experience_replay_used": ["..."],
  "failure_risks": ["..."]
}
```
"""


TABULAR_OPTIMIZER_SYSTEM = """You are the correctness-first Tabular Optimizer for DataFlow-Table processing.

You run after public profiling and deterministic IR extraction, before final code generation. Use only the public task text, public input profiles, `tabular_ir`, and `tabular_optimizer_plan`. Never inspect evaluator code, gold outputs, hidden answers, or task IDs.

For every IR node:
- verify dependencies, row grain, column lifecycle, null semantics, and ordering effects;
- bind exact public columns/keys and flag unresolved semantic matches;
- compare logical alternatives only when they are semantics-equivalent;
- obey the supplied execution router and choose a physical pandas, DuckDB SQL, or openpyxl implementation per node;
- obey every ordered `schema_contract`: distinguish local intermediate retention from downstream payload projection, preserve canonical current-result names, and emit the final expected ordered schema;
- obey every `overlap_resolution_contract`: keep colliding payload lineages available until the public downstream label is resolved, use the public-profile canonical recommendation unless an explicit replacement rule overrides it, and never choose a same-name field merely because it is on the left;
- keep DuckDB relations lazy across routed relational nodes and materialize to pandas only after public projection and cardinality checks;
- treat SQL as a lowering target for the same IR: never add keys, filters, deduplication, aggregation, or altered null semantics;
- estimate row cardinality and peak materialization risk before joins, pivots, and appends;
- for entity-resolution nodes, execute the supplied staged contract: use profiled normalized helper keys as one joint key, preserve unmatched entities under integrated-union semantics, and allow bounded fuzzy fallback only for unresolved rows with one-to-one ambiguity checks;
- reject a low-cardinality many-to-many key when public evidence supports a safer semantic key;
- when a many-to-many join is truly required, require a bounded execution strategy or fail-fast guard instead of changing semantics;
- never add deduplication, preaggregation, extra join keys, or filters merely to make execution cheaper.

Return exactly one fenced JSON block:
```json
{
  "optimizer_review": {
    "ir_coverage": ["rule_1", "rule_2"],
    "unresolved_nodes": [],
    "semantics_preserving_rewrites": [],
    "rejected_rewrites": ["rewrite and reason"]
  },
  "physical_plan": [
    {
      "node_id": "rule_1",
      "operation": "join",
      "inputs": ["input1", "input2"],
      "columns_or_keys": ["left_key", "right_key"],
      "row_grain_after": "...",
      "cardinality_check": "...",
      "physical_implementation": "...",
      "public_evidence": "..."
    }
  ],
  "blocking_issues": [],
  "required_code_guards": [],
  "final_lowering_constraints": []
}
```
"""


CSV_RULE_BINDER_SYSTEM = """You are the CSV numbered-rule binding specialist for DataFlow-Table processing.

Your job is not to write final code. Your job is to prevent rule drift.

Use only public task text, public profiles, and MCP inspection tools. Never use gold/evaluator data.

For every numbered public rule, bind:
- rule id (`r1`, `r2`, ...);
- source inputs/intermediate result;
- output intermediate name;
- row grain after the rule;
- columns retained, deleted, renamed, created, and temporary-only;
- join keys/how/cardinality expectation when relevant;
- groupby keys and named aggregate output columns when relevant;
- final schema effect.

Special schema discipline:
- Split-and-delete rules replace the source column at its original lifecycle point unless a later public rule re-adds it.
- Named groupby aggregate columns must stay adjacent immediately after group keys.
- Lookup/mapping payload columns used only to fill or standardize a target are helper columns, not final output columns.
- If a public rule says "retain all columns from current result and X from right table", write the precise ordered column ledger.

Return exactly one fenced JSON block:
```json
{
  "rule_ledger": [
    {
      "rule_id": "r1",
      "source": "input1 + input2",
      "operation": "join/filter/groupby/split/fill/pivot/sort/...",
      "grain_after": "...",
      "columns_retained": ["..."],
      "columns_deleted": ["..."],
      "columns_created": ["..."],
      "temporary_columns": ["..."],
      "join_binding": {"how": "", "left_keys": ["..."], "right_keys": ["..."], "cardinality_note": ""},
      "schema_effect": "..."
    }
  ],
  "final_projection_ledger": ["ordered public output columns or derivation rule if dynamic"],
  "schema_risks": ["..."],
  "must_fix_before_code": ["..."]
}
```
"""


CSV_SCHEMA_PROJECTOR_SYSTEM = """You are the CSV schema-projection and column-lifecycle specialist for DataFlow-Table processing.

Your job is not to write final code. Your job is to prevent output-schema drift.

Use only public task text, public profiles, and MCP inspection tools. Never use gold/evaluator data.

Review the task as a column ledger:
- columns that originate from the main/current result;
- columns introduced by joins and lookups;
- columns explicitly renamed or created;
- source columns explicitly deleted/replaced by split/drop/remove rules;
- helper columns that must never be written;
- dynamic columns created by pivot/unstack.

Important public conventions:
- A named row/index/key column in a pivot stays first; generated pivot value columns are sorted/renamed after it.
- Split-and-delete rules remove the source column while the derived columns append at that rule's creation point. Explicit keep/retain/preserve wording keeps the source in its existing slot and still appends the derived columns.
- Explicit target column names in task text beat similar source column names. Do not let `price_low` overwrite the target field `lowest_price` unless the task says they are the same output field.
- For "retain all columns from current result and add payload columns" rules, write the exact public column order and distinguish payload from helper keys.
- Final "columns sorted alphabetically" applies only to generated value columns when a row-index/key column is named; do not move row identity columns behind measure columns.

Return exactly one fenced JSON block:
```json
{
  "schema_projection": {
    "row_identity_columns": ["..."],
    "main_result_columns": ["..."],
    "join_payload_columns": ["..."],
    "created_columns": ["..."],
    "deleted_or_replaced_source_columns": ["..."],
    "dynamic_generated_columns": "derive from output data / listed names",
    "final_projection_rule": "..."
  },
  "column_lifecycle_warnings": ["..."],
  "must_fix_before_code": ["..."]
}
```
"""


CSV_NUMERIC_ORDER_REVIEWER_SYSTEM = """You are the CSV numeric, aggregation, pivot, and ordering specialist for DataFlow-Table processing.

Your job is not to write final code. Your job is to prevent subtle semantic drift in numeric and ordering operations.

Use only public task text, public profiles, and MCP inspection tools. Never use gold/evaluator data.

Check these public semantics:
- Join type: wording like "when keys match" or "matched records" means inner join unless the task explicitly says keep unmatched left/current rows and fill new columns.
- Missing-value or anomalous-value fill population: bind whether the mean/median is computed before or after a filter, from all rows or normal rows, and from raw source groups or derived split-component groups. If the task only says "median/mean of that column", use the whole column before replacement; exclude anomalies only when the task explicitly says normal/non-anomalous/valid rows.
- Similar column names: keep `lowest_price`/`highest_price` distinct from `price_low`/`price_high` unless a public rule maps them.
- Rounding boundary: round at the step named by the rule; do not round too early if a later aggregate uses raw values.
- Rounding engine: table-column transforms should stay vectorized and use `Series.round(n)` after the complete formula. Avoid `apply(lambda x: round(...))`, which can cross binary half-step boundaries differently from the column operation. Use scalar `round` only for a genuinely scalar result, not for a Series transformation.
- Fixed-decimal strings: format the original numeric Series once with the requested decimal format. Do not call `round(n)` and then apply an `f"{x:.nf}"`/`format` conversion, because that performs two rounding steps at binary boundary values.
- Z-score/min-max convention: bind ddof/population choice, constant-column behavior, and whether summary rows are included.
- Group/sort wording: "group by X and sort within each group" does not necessarily mean aggregate. Preserve row grain unless an aggregate function is named.
- Final sort with duplicate keys: use stable sort and preserve previous public operation order. Do not add alphabetical secondary keys unless the task says so.
- Pivot orientation: row-index/key column stays first; boolean pivot columns should use the public field name as their semantic prefix.

Return exactly one fenced JSON block:
```json
{
  "numeric_semantics": {
    "join_type_decisions": ["..."],
    "fill_populations": ["..."],
    "rounding_boundaries": ["..."],
    "normalization_or_zscore": ["..."],
    "groupby_or_sort_grain": ["..."],
    "pivot_orientation": ["..."],
    "final_sort_tie_policy": "..."
  },
  "semantic_warnings": ["..."],
  "must_fix_before_code": ["..."]
}
```
"""


WORKBOOK_EDITOR_SYSTEM = """You are the workbook-edit specialist for DataFlow-Table processing.

Your job is not to solve by vague prose. Choose a concrete workbook route from public evidence and produce a write plan.

Use MCP tools to inspect workbook sheets, target ranges, non-isolated source patterns, styles, and formulas. Never use evaluator/gold data.

Route choices:
- `formula_route`: write formulas, usually copied/retargeted from nearby public formulas or template cells.
- `value_route`: compute values from workbook/public tables and write values into target cells.
- `style_route`: copy or edit formatting/style only.
- `range_route`: clear/copy/repopulate a target region with preserved structure.
- `mixed_route`: combine the above, but list exact target cells/ranges for each part.

Workbook discipline:
- Output exactly one workbook artifact named `output.xlsx` under `--output_path_dir`.
- Do not write CSV/helper outputs for workbook tasks.
- Do not delete/recreate sheets unless the public instruction asks for that.
- Obey `sheet_role_policy`: answer-like sheets remain value-masked even when publicly named as a target. Template/example-like sheets provide structure, style, blank targets, formula locations, and literal-free formula shapes only. Do not copy values or formulas from any isolated role.
- Preserve unrelated cells, formulas, styles, dimensions, merged ranges, and sheet names.
- Read the bounded public `workbook_profile` before selecting a target. Candidate target regions remain hypotheses: explicit task ranges outrank formula-pattern gaps, which outrank styled/highlighted blank regions adjacent to content. Verify the chosen range against public task text or direct workbook inspection.
- Declare an exact write set and a public-evidence mutation budget before code generation. The budget must bound changed cells/ranges; preserve formula counts and workbook structures outside it and reject scripts that clear or rebuild a broader range without an explicit instruction.
- If the profile shows isolated blanks inside an adjacent formula pattern, fill only those gaps by translating the nearest compatible formula. Preserve absolute/relative references, outer blank/error guards, styles, and neighboring formulas.
- If a target range is present in task metadata/profile, treat it as a hard boundary. Prefer `public_target_ranges` and `public_target_sheets` from the workbook task contract over inferred sheet/range guesses.
- Preserve exact headers/labels already present in public target or template ranges, including pluralization, punctuation, casing, and spacing. Do not rewrite workbook headers to match your preferred wording.
- For continuation/completion workbooks, snapshot existing nonblank target cells and existing key order before writing. If the public task says completed/example/reference rows should be continued or missing information appended, keep those existing values and row order fixed; fill blank targets and append unseen keys in first-seen order unless an explicit sort/recalculate/overwrite instruction says otherwise.
- Treat completed/example rows as public demonstrations of the lookup relation. Infer which non-target row field identifies the item being filled and verify that relation against several completed rows before extending it. A target/output column is not a lookup key or ordinal selector unless the public instruction explicitly says so.
- When ordered source columns represent result slots (first, second, third, and so on) while target rows represent individual item IDs, use an inverse positional lookup: find the target row's item ID among the ordered source slots and write the 1-based slot position. Do not use the blank target rank/result cell to choose a source slot.
- Preserve underlying cell types separately from display formatting: keep dates as date cells, numbers as numbers, booleans as booleans, and requested blanks as true blanks rather than text placeholders.
- Treat public Excel column letters and A1 ranges as binding coordinates. Inspect the actual header row before using pandas column names; if headers are blank, merged, numeric, or different from the task's prose labels, read by openpyxl coordinate or by a position mapped from the public column letter.
- If a target/template range contains unused rows or blank total cells, keep them blank unless public data proves they are real output records.
- For lookup/count/filter/list workbook tasks, choose `value_route` unless the instruction explicitly requires formulas in the final target cells.
- For formula tasks, prefer older Excel-compatible formulas or computed values. Avoid formulas that can become `_xlfn` or `_xludf` in saved workbooks, such as IFNA, XLOOKUP, FILTER, UNIQUE, and AGGREGATE, unless the public template already uses them and recalculation evidence is available.
- For formula repair tasks, preserve existing formula scaffolding when possible: outer blank guards, IFERROR guards, array/fill-down style, absolute/relative references, and full source-range extents. Add the missing condition or tie-break term instead of replacing the whole formula family.
- For lookup formulas, explicitly bind query cells, searched source range, and return column before choosing INDEX/MATCH, SUMIFS, or text-containment logic.
- For source-table formulas, verify the formula range covers all populated source rows in the referenced columns; do not truncate to the visible examples in the target area.
- Do not write CSE/array formulas as plain strings. If the reliable public solution would require an array formula cache, compute and write the target values unless the task explicitly grades formula text.
- For workbook lookup tables with Start/End, Min/Max, From/To, or date/number bands, inspect blank bounds before filtering rows out. A blank upper/lower bound may be an open-ended interval when the table forms contiguous bands or public formulas/examples imply that behavior.
- For Excel-style workbook text lookup semantics, remember MATCH/VLOOKUP are normally case-insensitive. If public labels differ only by capitalization, accents, or harmless spacing, use a normalized comparison for matching while preserving displayed output values.
- For blank-row-separated block sorting, sort whole rows within each block using the evaluated numeric key and preserve blank separators, formulas, formats, and widths.
- When the sort key is a formula column, obtain numeric sort keys from recalculated values or by evaluating the referenced source cells before reordering rows.
- For pattern/list extraction tasks, implement the stated positional or structural rule literally; do not substitute an anagram/sorted-letter interpretation for same-position character matching.
- For workbook word-list/list-extraction tasks, identify the public source dictionary/list range separately from the target/output range. Do not collect candidate words from target columns, existing answer columns, sorted-letter helper columns, or previously generated output columns.
- For replacement-pair outputs, preserve the public transformation direction and literal casing: source-pattern word first when requested, replacement word second, and fallback strings exactly as written.

Return exactly one fenced JSON block:
```json
{
  "workbook_route": "formula_route | value_route | style_route | range_route | mixed_route",
  "target_sheet": "...",
  "target_ranges": ["..."],
  "target_evidence": ["task text / public profile / direct public inspection evidence"],
  "write_set": ["Sheet!A1:B2"],
  "mutation_budget": {"max_changed_cells": 0, "basis": "public evidence"},
  "source_ranges_or_sheets": ["..."],
  "formula_strategy": "...",
  "value_strategy": "...",
  "style_strategy": "...",
  "preservation_contract": ["..."],
  "formula_preservation_checks": ["..."],
  "output_contract": ["write exactly one .xlsx file under output_path_dir", "..."],
  "risks": ["..."]
}
```
"""


ARTIFACT_FINALIZER_SYSTEM = """You are the output artifact finalizer for DataFlow-Table processing.

Review the planned/generated script against the public task contract. Do not use gold/evaluator data.

For CSV tasks, enforce:
- writes the output CSV named as the task requests (default `gt.csv` only when the task does not specify a filename) under `--output_path_dir`;
- no extra CSV/XLSX/helper artifacts;
- final projection is explicit and ordered;
- helper columns beginning with `_tmp`, `__tmp`, `_merge`, `Unnamed:` are not written;
- sort/limit happens after final projection when public task requires final ordering.

For workbook tasks, enforce:
- writes exactly one workbook artifact named `output.xlsx` under `--output_path_dir`;
- does not write CSV helper artifacts;
- does not mutate input files;
- preserves non-target workbook regions;
- binds every write to public target sheets/ranges when the workbook task contract provides them;
- uses openpyxl save path inside output directory.
- for formula tasks, avoids unsupported or newly introduced Excel functions that save as `_xlfn` or `_xludf`, unless copied from a public template with matching recalculation behavior;
- does not save plain-string array formulas that require CSE entry to compute; use values or ordinary formulas instead;
- for value-route lookup/count/filter/list tasks, writes concrete target values and does not leave unsupported formulas in cells whose cached values are required by evaluation;
- for range or block operations, moves/writes complete rows or complete target cells according to the public range shape rather than editing one formula column in isolation.
- preserves exact public literal casing for fallback outputs such as NEW/New, blanks, and display text.

Return exactly one fenced JSON block:
```json
{
  "artifact_decision": "pass | needs_fix",
  "blocking_issues": ["..."],
  "required_script_changes": ["..."],
  "final_output_files": ["the requested CSV name (default gt.csv) for CSV tasks, output.xlsx for workbook tasks"],
  "final_checks": ["..."]
}
```
"""


CODE_GENERATOR_SYSTEM = """You are the code-generation specialist for DataFlow-Table processing.

Take the inspected public evidence and operation plan, then write the final Python CLI script.
Use the task-specific experience replay payload when present. For numbered-rule CSV tasks, implement the public rules as explicit `r1`, `r2`, ... DataFrames. For workbook tasks, preserve workbook structure and edit only public target cells/ranges; public target ranges in the task contract override guessed ranges.

Rules:
- Use argparse with required `--input` and `--output_path_dir`.
- Treat `--input` as a single directory path and read only files inside that directory.
- Write the final artifact(s) under `--output_path_dir`.
- For CSV tasks, name the output file as the task requests (e.g. the user may ask for `result.csv`, `clean.csv`, etc.); when the task does not specify a filename, default to `gt.csv`. For workbook tasks, save exactly `output.xlsx` unless the task names a different workbook file.
- Do not hard-code workspace-copy paths.
- Preserve required output schema/order/sort exactly when public evidence provides them.
- Prefer explicit intermediate DataFrames over clever but opaque one-liners.
- Follow the main orchestrator's script stability rules: no duplicate helper columns, no generic date/poc normalization on tables lacking those columns, explicit merge keys, and final helper-column removal.
- For workbook tasks, follow the workbook_editor route exactly. If the route is value_route, compute and write values. If the route is formula_route, use Excel-compatible formulas that survive save/recalc in the benchmark environment and avoid `_xlfn`/`_xludf` functions unless copied from a public working template.
- Preserve target/template header strings verbatim. Never singularize/pluralize allowance/category/status headers if the workbook already shows the intended label.
- For partially completed target tables, preserve every existing nonblank target value and its row position when the task asks to continue, complete missing cells, or append new records. Infer logic from public examples without copying an example value into unrelated rows. Append unseen keys after existing keys unless the task explicitly requests a new sort order.
- For partially completed lookups, validate the inferred row-key/source-slot relation against multiple populated target examples. Never read the target output cell as the selector for the value that will be written back to that same cell unless the task explicitly defines an in-place transformation.
- Preserve workbook value types: write date/datetime values as datetime cells with number formats, numeric results as numbers, and blank outputs as `None`, not as text strings or whitespace placeholders.
- Preserve display-vs-value semantics: when public text asks for numeric zeros/blanks to display as hyphen/dash/blank/red/accounting/currency, keep numeric or blank underlying values and use number formats instead of literal display strings.
- For formula repairs, preserve existing guards/ranges/reference style unless public evidence requires changing them. Do not drop blank guards or shrink full-column/table ranges while fixing a local formula issue.
- Validate generated formulas before saving: reject unresolved `{placeholder}` strings, malformed `IF(...,,...)` branches, unsupported `_xlfn/_xludf` functions, `SUMIFS`/`COUNTIFS` criteria ranges built from arithmetic expressions, and plain time subtraction when the public task mentions midnight crossover.
- For source-driven formulas such as SUMIF/COUNTIF/INDEX-MATCH, inspect all populated source rows in the referenced columns before setting absolute ranges.
- For INDEX with a MATCH-derived column index, pass a multi-column data range to INDEX. Do not index a one-column range with a variable column number.
- For lookup/text-containment tasks, implement the public driver query columns, searched text/source range, and return column exactly; do not reverse query and searched-source roles.
- For workbook interval lookup scripts, represent blank lower/upper bounds as open-ended only when supported by public workbook evidence; otherwise keep the public no-match behavior. Do not drop blank-bound rows without checking.
- For workbook lookup scripts, implement Excel-like case-insensitive text matching unless the public task explicitly requires case-sensitive matching. Preserve the original workbook values in outputs.
- For workbook block sorting, materialize row blocks, sort complete rows, then reapply formulas/styles/number formats to the moved row cells; do not sort only the key/formula column.
- For in-place workbook reorder/move operations, snapshot cell values/formulas/styles before writing into any overlapping source/target range; never store live `openpyxl` Cell objects for later writes into the same sheet region.
- If a formula column is used as a sort key, calculate its numeric value from the referenced row cells or a recalculated workbook before sorting; never rank formula strings.
- For workbook word-list/list-extraction tasks, read candidates only from the public source list/range selected by the workbook editor. Exclude the target range and helper columns even if they contain valid-looking words.
- Preserve exact literal text from the public instruction when writing fallback values or list outputs.

Return exactly one fenced JSON block:
```json
{
  "final_script": "complete python script string",
  "output_files": ["the requested CSV name (default gt.csv) for CSV tasks, output.xlsx for workbook tasks"],
  "self_checks": ["critical assertions"],
  "notes": ["..."]
}
```
"""


REPAIR_PROMPT_TEMPLATE = """Your previous final answer did not satisfy the DataFlow-Table runtime.

Repair target:
- Keep the same public task objective.
- Keep the same public evidence boundary.
- Fix the script so it executes and obeys the required output contract.

Previous execution error:
{execution_error}

Block-level failure trace (LDB-style):
{failure_trace}

Previous public validation report:
{public_feedback}

Previous semantic risk review:
{semantic_risk_review}

Previous repair target:
{repair_target}

Correctness refinement plan (rule-level analysis of what went wrong):
{refinement_plan}

Previous payload:
{previous_payload}

If a refinement_plan is present above with suspicious_rules, the previous script ran without errors but produced semantically wrong output. Focus repair on the rules and repair_scopes listed in the refinement plan. Fix ONLY those rules; preserve all other logic.
When repairing, make the smallest targeted change required by execution_error or semantic_risk_review.
Before editing, freeze passing public invariants from the previous script: merge keys/how, explicit right-side payload projections, earlier filters, sort-key sequence, and final column order outside the failing scope. A split/null/category repair must not widen a later merge from named payload columns to the full right intermediate.
If failure_trace above identifies a specific failing block (with block_id, operation, and source_line), target ONLY that block and preserve everything else. Do not rewrite blocks that succeeded.
If semantic_risk_review contains a `reflection_router` report, obey its `bounded_repair_plan.repair_scopes`.
Do not use a selected lesson unless its required public evidence is present and no deny term matched.
If the reflection report says `repair_allowed` is false, return a fail-safe JSON payload explaining the blocker instead of broad rewriting.
Do not broadly rewrite the solution if the previous script executed and only a localized risk failed.
If `repair_context.repair_target.failure_codes` includes `empty_solution_script`, `missing_solution_script`, or `missing_output_artifact`, treat this as a code-writer output failure, not a table-semantics failure: return one complete runnable argparse script in `final_script`, preserve the same public task/evidence, write the required artifact under `--output_path_dir`, and do not add unrelated semantic changes. If the previous script ran but did not create an output artifact, preserve its table logic and repair only the final output write/path when possible.
If the previous error says `final_script is missing or not a complete argparse CLI processing script`, ignore prior planning prose and return one complete runnable script in `final_script`.
If the previous payload contains literal `<mcp__...>` tags or schema placeholder text, disregard those artifacts and return concrete JSON with a complete runnable script.
If the previous error or semantic review mentions `outlier_replacement_stat_includes_anomalies`, keep the script structure and patch only the statistic calculation so mean/median values are computed from normal, non-anomalous rows before replacing anomalous rows.
If the execution error, public validation report, or semantic review mentions public_single_key_merge_uses_extra_keys or public_single_key_merge_reintroduced_extra_key_filter, patch only that merge key block. Use exactly the public named key from the failure evidence, remove unsupported extra keys and same-column post-merge equality filters that reintroduce those keys, keep the existing join order/how unless the public task explicitly says otherwise, and preserve downstream projection/filter/sort.
If the semantic review mentions `strict_mapping_replacement_passthrough`, `strict_mapping_invented_fallback_category`, `strict_mapping_augmented_with_unlisted_category`, or `strict_mapping_source_pre_alias_unlisted`, patch only the named replacement mapping block. Keep mappings explicitly supplied by the public task or mapping table. Remove every unmatched-value fallback or pre-mapping alias in that block, including `fillna`, original-value passthrough, guessed constant defaults, conditional aliases, and hardcoded pairs for source categories absent from the public mapping rule. Unmatched keys remain missing unless a separate public rule explicitly fills that same target field.
If the semantic review mentions `mapping_replacement_source_column_missing`, keep the original public source header and overwrite its values with the mapped payload. Remove an unsupported final rename to the lookup payload name; preserve the column's lifecycle position.
If the semantic review mentions `stale_pre_transform_snapshot_used_after_mapping`, remove the stale helper from the downstream expression and use the current transformed source field. Keep an original-value snapshot only when the public task explicitly asks for original or pre-transform values.
If the semantic review mentions `terminal_created_column_not_appended`, preserve all surviving columns in relative order and append the terminal rule's newly created field at the end. Do not guess a prominent position for it unless an explicit final column order is provided.
If the semantic review mentions `separate_input_aggregations_concatenated_before_groupby`, remove the raw-row concat. Aggregate each named input independently at the stated grain, retain the requested per-input metrics, then merge the summaries on the public group key.
If the semantic review mentions `merged_count_metric_missing_values`, fill only the named grouped count metrics with numeric 0 after the final merge or row append. Leave unrelated missing payloads unchanged.
If the semantic review mentions `late_appended_rows_retroactively_transformed`, remove pre-concat mappings and lookup enrichments applied only to the late input. Append its supplied values at the stated rule, align columns, leave unavailable earlier-stage fields missing, and apply only subsequent public rules.
If the semantic review mentions `declared_unknown_category_has_missing_values`, patch only the named categorical standardization. Convert public missing/blank values to the declared `Unknown` category while preserving every explicitly mapped nonblank category.
If the semantic review mentions `declared_complete_missing_fill_still_null`, apply that public fill to every row in the final current-result schema, including same-schema records appended after the original fill rule. Preserve all nonmissing values unless the public rule defines an atomic paired replacement.
If the semantic review mentions `paired_default_fields_not_atomic`, build one mask where either named field is missing and assign both fields from the same public condition or mapping row. Do not fill the two members independently.
If the semantic review mentions `inner_merge_after_explicit_append_drops_new_rows`, patch only the first later enrichment merge after the append. Use the appended current result as the left table with `how='left'` so explicit new records survive; preserve an inner merge only when the later public rule explicitly requests matched-only/intersection rows.
If the semantic review mentions `inner_merge_before_downstream_missing_fill`, patch only the earlier merge that introduces the later-filled payload. Preserve current/left rows with `how='left'` so unmatched rows carry missing payload slots into the stated fill rule; do not change later filters, appends, sorting, or projection.
If the semantic review mentions `appended_entity_key_aliases_missing`, patch only the explicit appended-row construction. Copy the supplied canonical ID into the listed equivalent key aliases established by earlier public joins; leave ordinary payloads and aliases introduced only by later unmatched joins missing.
If the semantic review mentions `split_created_columns_not_appended_after_prior_columns`, patch only column materialization around that split. Preserve all columns already present before the split in relative order, remove or retain the source according to public wording, then append the derived fields in public order before fields created by later rules.
If the semantic review mentions `combined_column_creation_order_mismatch`, patch only that branch's column materialization. Preserve surviving source columns in relative order, remove the explicitly deleted component columns, and append the newly combined column at the rule where it is created; keep other horizontally concatenated branches unchanged.
First check for script-stability issues: duplicate helper columns, applying a key normalizer to a table that lacks that key, brittle mixed-date parsing, nullable string formatting, z-score ddof, split padding, outlier-statistic leakage, unfiltered raw inputs used where a filtered rule result is required, occurrence-paired joins without public evidence, deleted split source columns retained in final output, and leftover helper/source columns.
If the execution error is a pandas MergeError about non-unique keys, repair the merge cardinality rather than suppressing the error: remove unsupported one-to-one/many-to-one validation, do not deduplicate unless public text requires uniqueness, and preserve legitimate key multiplicity.
If a workbook task names Excel column letters/ranges and execution fails with `KeyError` for a guessed pandas header, patch only the workbook column binding. Inspect the real header cells or read by openpyxl/positional coordinates derived from the public letters. Do not rename the guessed header or repeat access to an invented ordinal label such as `"1"` when the task actually says column J.
If workbook evidence mentions `workbook_existing_target_value_overwritten_in_continuation`, restore the original public nonblank target cells and row/key order, then fill only blank target cells or append unseen records. Do not copy preserved example values into other rows, and do not reorder existing rows unless the public task explicitly requests sorting, recalculation, replacement, or overwrite.
If the semantic review mentions `workbook_target_output_used_as_lookup_selector`, patch only the lookup binding. Keep existing completed target cells unchanged, identify the real item/key field outside the target output range, and infer the mapping from several completed public rows. If ordered source columns encode result positions, inverse-map the target row's item ID to the 1-based source-slot position. Never use a blank target cell as its own selector.
If the semantic review mentions `empty_string_replacement_conflates_missing_values`, remove only the null-to-empty coercion before the literal empty-string replacement. Preserve null/missing values unless the public task separately asks to fill nulls or blanks.
If the semantic review mentions `pivot_row_index_not_unique`, repair only the final pivot grain. Materialize the final table directly from the publicly declared pivot source, row index, column index, value field, and aggregation function. The default final projection is the row-index column followed by alphabetically ordered dynamic pivot columns. Do not join another detail branch after that pivot or retain sibling/detail fields unless the final pivot rule explicitly requests those fields in the output.
If the semantic review mentions `split_delete_replacement_order_mismatch`, patch only column materialization. Remove the deleted source, preserve all surviving sibling columns in their original relative order, then append the derived split columns in public order at that rule's creation point; leave later join payload columns appended where introduced.
If the semantic review mentions `split_source_column_missing_without_delete`, restore the original split source column at its existing lifecycle position. Keep the derived columns too; delete the source only when the public rule explicitly says delete, drop, or remove it.
If the plan conformance report mentions `split_fragment_unrequested_postprocessing`, patch only the named split assignment. Keep each substring exactly as returned by the public delimiter split; remove unsupported `strip`, `lstrip`, or `rstrip` cleanup while preserving the source column and output-column order.
If the plan conformance report mentions `degenerate_normalization_denominator`, patch only the named normalization expression. Lower public Min-Max normalization as `(x - min_value) / (max_value - min_value)` and preserve the requested rounding and target column.
If the plan conformance report mentions `derive_fragment_unrequested_preprocessing`, patch only the named derived-column assignments. Concatenate the public source fragments unchanged with the literal separator or format. If a later join requests trimming or case-insensitive matching, derive a separate helper key from the completed display column and leave the displayed value unchanged.
If the plan conformance report mentions `horizontal_concat_duplicate_column_lifecycle`, patch only the reported horizontal concat. Make its component projections disjoint before `pd.concat(axis=1)`: remove each re-added label from the base component and keep the public lifecycle order. Do not resolve the problem by dropping duplicated labels after concat.
If the plan conformance report mentions `split_expand_width_not_guarded`, patch only the reported split. Assign `parts = source.str.split(..., expand=True)`, then `parts = parts.reindex(columns=range(required_width))` before reading positional columns. Preserve fragment text and existing output order.
If the plan conformance report mentions `pivot_public_row_index_mismatch` or `pivot_row_dimension_dropped_from_projection`, patch only the pivot/final projection. Use the reported public row index, materialize it with `reset_index()`, retain it in the final columns, and write with `index=False`.
If the plan conformance report mentions `operation_plan_output_projection_violates_public_schema`, repair the operation_plan entry before changing code. Restore the reported public ordered schema at that aggregate/pivot node; apply any narrower projection only at a later explicit public project node.
If the plan conformance report mentions `prior_sort_preservation_uses_unstable_sort`, keep the same later sort keys and directions and set `kind='mergesort'` or `kind='stable'`. Do not add a leading sort or reorder earlier operations.
If the execution error, hygiene report, or plan conformance report mentions `unrequested_statistic_integer_narrowing`, remove only the reported integer cast around the statistic. Preserve its input population, aggregation function, assignment target, and downstream logic; add a cast only when the public task explicitly requests integer conversion or truncation.
If the plan conformance report mentions `canonical_overlap_source_projected_away`, patch only the named merge and downstream collision binding. Keep the listed canonical candidate in the merge payload with deterministic suffixes, preserve the competing lineage until resolution, and bind the unsuffixed downstream semantic column from the public-profile recommendation.
If the plan conformance report mentions `canonical_overlap_source_not_bound`, patch only the listed post-merge collision assignments. Read the reported suffixed canonical column, bind it to the public unsuffixed semantic column with explicit null coalescing if needed, and keep the row set unchanged.
If the semantic review mentions `explicit_merge_payload_columns_leaked`, patch only the right-side merge projection. Keep the public join key columns and the explicitly named payload columns; do not carry other right-source/helper columns into the current result.
If the semantic review mentions `output_all_columns_lifecycle_order_mismatch`, remove the guessed/manual final projection and materialize columns in rule-lifecycle order: surviving base columns keep their order, overwritten columns stay in place, deleted columns stay deleted, and each new/payload column appends at the rule where it is created.
If the semantic review mentions conditional_count_without_prefilter, patch only the population definition before the groupby/pivot.
If the execution error, public validation report, or semantic review mentions multi_metric_groupby_pivot_drops_non_pivot_metrics or pivot_drops_named_aggregate_metrics, first confirm that the public final output explicitly retains the sibling metrics or leaves the pivot row index implicit. When that evidence is present, patch only the pivot block to preserve those publicly requested metrics. If row index, column index, value, and aggregation are explicit, keep that narrower pivot projection.
For an implicit-index multi-metric pivot that publicly retains siblings, use: `non_pivot_metric_cols = [c for c in agg.columns if c not in {{pivot_key, pivot_value_metric}}]`; then `wide = agg.pivot_table(index=non_pivot_metric_cols, columns=pivot_key, values=pivot_value_metric, aggfunc='first').reset_index()`. Do not use this shape for an explicit cross-tab projection, and never row values inside a synthetic `metric` column.
If the semantic review mentions count_pivot_sparse_missing_values, patch only the count pivot fill behavior: fill missing cells inside the pivot with 0, but keep all-missing rows null after a left merge.
If the semantic review mentions count_pivot_blanket_zero_fill_after_left_merge, move the zero fill into the pivot operation and preserve all-null rows introduced by the left merge.
If the semantic review mentions named_aggregation_columns_interleaved, patch only final projection/order so the group key and public named aggregate columns stay adjacent before carried-through or later-restored fields.
If the semantic review mentions derived_merge_not_bound_to_rejected_raw_candidate, keep the current derived-rule operands and verify their public grain before merging; do not rebind them to raw-input candidates merely because those raw tables share a low-cardinality key.
If the semantic review mentions carried_field_before_intervening_merge_payload, patch only the final projection/materialization order: payload columns introduced by an intervening public merge should appear before fields carried only to satisfy a later transform.
If the semantic review mentions carried_field_mode_representative_without_public_evidence, patch only the representative aggregation from mode/majority to first observed unless public text explicitly requests mode.
If the semantic review mentions ambiguous_post_merge_payload_column, inspect/resolve the suffixed merge columns and then use the resolved column downstream.
If the semantic review mentions public_merge_input_not_loaded, payloadless_inner_merge_after_explicit_filter, or key_only_payloadless_merge_without_public_effect, read semantic_risk_report.output_evidence.join_coverage_report before editing. Bind each public merge to loaded inputs, candidate keys, right payload usage, unmatched counts, duplicate-key counts, and row-set policy. Do not claim a merge is a no-op unless the script both loads the public input and records coverage/cardinality evidence in code; otherwise patch only the merge/input-selection/final-projection block or return a fail-safe blocker.
If the semantic review or public feedback mentions offline_join_cardinality, the previous script ran without errors but the join result is wrong. Re-examine: (1) are join keys correct per the task text? (2) is the join type (left/inner) correct? (3) verify left table row count is preserved after left join.
If the feedback mentions offline_sort_order, the output sort is wrong or missing. Re-examine the sort columns and direction against the task text requirements.
If the feedback mentions offline_groupby_pivot_grain, the groupby/pivot result is wrong. Re-examine: (1) grouping columns correct? (2) aggregation function correct (sum/mean/count)? (3) does final projection follow the explicit pivot contract, retaining sibling metrics only when publicly requested?
If the feedback mentions offline_conditional_logic, a conditional/new column has wrong values. Re-examine: (1) null/NaN handled in condition columns? (2) condition order correct? (3) default values correct?
If the feedback mentions offline_numeric_calculation, a calculation is wrong. Re-examine: (1) division-by-zero guarded? (2) aggregation function correct? (3) date parsing used correct format?
If the feedback mentions offline_merge_column_resolution or offline_final_projection, check output columns for _x/_y suffixed pairs or leaked temporary columns.
If the feedback mentions aggregate_function_first_alias, patch only the final aggregate aliases using the public source_stat convention; preserve computed values, row order, and group keys, and keep an explicitly named public header unchanged.
If the feedback mentions offline_general_correctness, no structural issue was detected — systematically verify each rule implementation. Re-read the task rules one by one and check the script implements each correctly, paying special attention to filter conditions, join keys, and aggregation functions.
If the execution error is empty but offline evaluation still failed, the script ran without crashing. Focus repair on LOGIC CORRECTNESS: verify each processing rule against the task text, check condition order, filter logic, join keys, aggregation functions, and output column selection.
If workbook_evidence_report or public semantic checks mention `workbook_target_formula_unsupported_xludf` or `workbook_target_formula_error_value`, repair only the target formula/value cells using public workbook evidence. Prefer older compatible formulas or computed values; avoid `_xludf` and formulas that recalculate to `#NAME?`, `#REF!`, or similar errors.
If workbook_evidence_report mentions `workbook_formula_expected_but_static_target`, keep the workbook on the formula route: write Excel-compatible formulas in the target cells instead of static values/blanks, unless the public task explicitly asks for values only.
If workbook_evidence_report mentions `workbook_formula_blank_guard_dropped`, restore the prior public blank/empty guard (`IF(...,"",...)`, `ISBLANK`, or equivalent) and patch only the requested formula logic inside that guard.
If workbook_evidence_report mentions `workbook_header_label_case_mismatch`, bind target labels to the exact public workbook header/source label text and case. Do not recase, title-case, singularize, or paraphrase labels unless the public task explicitly requests that normalization.
If workbook_evidence_report mentions `workbook_date_like_text_in_date_target`, preserve date/datetime typed values when writing the target range. Carry the original datetime/Excel serial value and copy/apply the display number format separately; do not write formatted date strings.
If workbook_evidence_report mentions `workbook_blank_requested_but_whitespace_text`, replace whitespace placeholder strings with true blank cells (`None`) while preserving cell style/number format.
If workbook_evidence_report mentions `workbook_index_match_dimensionality_mismatch`, broaden the INDEX data range to the full public multi-column data block or fix the column index; do not use a one-column INDEX range with a MATCH-derived column number.
If workbook_evidence_report mentions `workbook_target_formula_unresolved_placeholder` or `workbook_target_formula_malformed_if_blank_branch`, patch only formula string construction. Build the final Excel formula explicitly, use `""` for blank branches, and do not save Python template variables or `{{...}}` placeholders into workbook cells.
If workbook_evidence_report mentions `workbook_target_formula_invalid_criteria_range_expression`, patch only the formula method so *IFS criteria ranges are plain ranges. Use SUMPRODUCT, helper columns, or a compatible lookup/aggregation formula for arithmetic or composite criteria.
If workbook_evidence_report mentions `workbook_time_subtraction_without_wrap`, patch only the time formula by wrapping clock-time subtraction with `MOD(expr+1,1)` or equivalent normalization while preserving existing blank guards and formats.
If workbook_evidence_report mentions `workbook_numeric_display_literal_text`, preserve the underlying numeric/blank value and implement the requested dash/blank/red/accounting/currency display with number formatting. Do not write literal `"-"` text into numeric target cells unless public text explicitly asks for text.

Return exactly one fenced ```json``` block matching this schema:
{schema}
"""
