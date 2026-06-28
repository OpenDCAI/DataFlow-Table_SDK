from __future__ import annotations

import re
from typing import Any

from ..runtime.guardrail_registry import build_compact_guardrail_context


def build_experience_replay(
    *,
    task_objective: str,
    workspace_manifest: list[dict[str, Any]],
    workbook_task_contract: dict[str, Any],
    data_profiling: dict[str, Any],
) -> dict[str, Any]:
    """Select compact public lessons for the current SDK task."""
    task = task_objective or ""
    lowered = task.lower()
    filenames = [str(item.get("local_name") or item.get("name") or item.get("filename") or "") for item in workspace_manifest]
    suffixes = {name.rsplit(".", 1)[-1].lower() for name in filenames if "." in name}
    is_workbook = bool(suffixes & {"xlsx", "xlsm", "xls"}) or _looks_like_workbook_task(lowered)
    has_numbered_rules = re.search(r"\brule\s+\d+\b", lowered) is not None
    features = _detect_features(lowered)

    lessons: list[str] = []
    checklist: list[str] = []
    repair_bias: list[str] = []

    if is_workbook:
        lessons.extend(_spreadsheet_lessons(features))
        checklist.extend(_spreadsheet_checklist(features))
        repair_bias.extend(_spreadsheet_repair_bias(features))
        family = "spreadsheet_workbook"
    elif has_numbered_rules or len(filenames) > 1:
        lessons.extend(_rit_multirule_lessons(features))
        checklist.extend(_rit_multirule_checklist(features))
        repair_bias.extend(_rit_repair_bias(features))
        family = "csv_multirule"
    else:
        lessons.extend(_single_table_lessons(features))
        checklist.extend(_single_table_checklist(features))
        repair_bias.extend(_rit_repair_bias(features))
        family = "csv_single_table"

    profile_summary = _profile_summary(data_profiling)
    if profile_summary:
        checklist.append(profile_summary)

    control_plan = _control_plan_for_family(family, features)
    modality = "xlsx" if is_workbook else "csv"
    guardrail_context = build_compact_guardrail_context(
        task_objective=task,
        modality=modality,
        public_evidence=_public_evidence(
            features=features,
            filenames=filenames,
            workbook_task_contract=workbook_task_contract,
            data_profiling=data_profiling,
            is_workbook=is_workbook,
        ),
    )

    return {
        "schema_version": "tableflow.sdk_experience_replay.v1",
        "family": family,
        "detected_features": sorted(features),
        "sdk_control_plan": control_plan,
        "guardrail_context": guardrail_context,
        "lessons": _dedupe(lessons)[:44],
        "preflight_checklist": _dedupe(checklist)[:24],
        "repair_bias": _dedupe(repair_bias)[:8],
        "forbidden": [
            "do not use gold, evaluator output, hidden answers, or task-id-specific logic",
            "do not copy expected values into code; derive from public inputs or public task text",
            "do not broaden repair when a localized blocker identifies the failure",
        ],
    }


def _public_evidence(
    *,
    features: set[str],
    filenames: list[str],
    workbook_task_contract: dict[str, Any],
    data_profiling: dict[str, Any],
    is_workbook: bool,
) -> set[str]:
    evidence: set[str] = set()
    csv_count = sum(1 for name in filenames if name.lower().endswith((".csv", ".tsv")))
    workbook_count = sum(1 for name in filenames if name.lower().endswith((".xlsx", ".xlsm", ".xls")))
    if csv_count >= 1:
        evidence.add("left table")
    if csv_count >= 2:
        evidence.add("right table")
    if csv_count >= 2 and "join" in features:
        evidence.add("candidate join keys")
    if features & {"groupby", "pivot"}:
        evidence.update({"group keys", "aggregation functions"})
    if features & {"sort", "groupby", "pivot", "string", "numeric"}:
        evidence.add("output schema")
    if is_workbook or workbook_count:
        evidence.update({"target range", "target cell"})
    if _workbook_public_target_ranges(workbook_task_contract):
        evidence.add("target range")
    if features & {"date_time"}:
        evidence.update({"date source range", "requested date format"})
    if features & {"workbook_lookup", "lookup"}:
        evidence.update({"lookup table", "criteria cells"})
    if features & {"workbook_count", "groupby"}:
        evidence.update({"criteria column", "value columns"})
    if data_profiling:
        evidence.add("public profile")
    return evidence


def _workbook_public_target_ranges(workbook_task_contract: dict[str, Any]) -> list[str]:
    task_contract = workbook_task_contract.get("task_contract")
    if isinstance(task_contract, dict):
        constraints = task_contract.get("excel_range_constraints")
        if isinstance(constraints, dict):
            ranges = constraints.get("public_target_ranges")
            if isinstance(ranges, list):
                return [str(item) for item in ranges]
    constraints = workbook_task_contract.get("excel_range_constraints")
    if isinstance(constraints, dict):
        ranges = constraints.get("public_target_ranges")
        if isinstance(ranges, list):
            return [str(item) for item in ranges]
    return []


def _looks_like_workbook_task(lowered: str) -> bool:
    workbook_terms = [
        r"\bworkbook\b",
        r"\bworksheet\b",
        r"\bsheet\b",
        r"\bsheets\b",
        r"\bcell\b",
        r"\bcells\b",
        r"\bformula\b",
        r"\bformulas\b",
    ]
    return any(re.search(pattern, lowered) for pattern in workbook_terms)


def _control_plan_for_family(family: str, features: set[str]) -> dict[str, Any]:
    if family == "spreadsheet_workbook":
        required = ["workbook_editor", "artifact_finalizer"]
        route = "workbook_formula_value_style_range"
        gates = [
            "choose formula/value/style/range route from public workbook evidence",
            "output exactly one workbook artifact under output_path_dir",
            "do not create CSV/helper artifacts for workbook tasks",
            "bind writes to public target sheets/ranges when target metadata is present",
            "preserve non-target workbook regions unless public task says otherwise",
        ]
        if "formula" in features:
            gates.append("verify formula placement and relative references before final JSON")
        return {
            "route": route,
            "required_subagents": required,
            "finalizer_gates": gates,
        }
    if family == "csv_multirule":
        required = ["csv_rule_binder", "artifact_finalizer"]
        if features & {"join", "string"}:
            required.append("csv_schema_projector")
        if features & {"groupby", "pivot", "sort", "fill", "numeric"}:
            required.append("csv_numeric_order_reviewer")
        return {
            "route": "csv_numbered_rule_ledger",
            "search_route_strategy": _csv_search_route_strategy(features),
            "required_subagents": required,
            "finalizer_gates": [
                "every numbered public rule has one named intermediate rN",
                "final projection follows the public column lifecycle, not alphabetical guessing",
                "temporary/helper columns are dropped before writing gt.csv",
                "output exactly gt.csv for CSV tasks",
            ],
        }
    return {
        "route": "csv_direct_transform",
        "search_route_strategy": _csv_search_route_strategy(features),
        "required_subagents": ["artifact_finalizer"],
        "finalizer_gates": [
            "final projection is explicit",
            "temporary/helper columns are dropped before writing",
            "output exactly gt.csv for CSV tasks",
        ],
    }


def _csv_search_route_strategy(features: set[str]) -> dict[str, Any]:
    """Compile the previous public route-search families into compact SDK guidance."""
    route_axes: list[str] = []
    if features & {"join"}:
        route_axes.append("relational_profile_precision")
    if features & {"groupby", "pivot", "numeric", "fill"}:
        route_axes.append("numeric_formula_precision")
    if features & {"string"}:
        route_axes.append("schema_projection_precision")
    if features & {"sort", "pivot"}:
        route_axes.append("output_reliability_safe")
    if not route_axes:
        route_axes.append("semantic_precision")
    return {
        "source": "distilled_public_route_search",
        "route_axes": route_axes,
        "selection_note": (
            "Use these as fixed workflow emphases inside the SDK route. They are public task "
            "features, not task-id switches or expected-answer shortcuts."
        ),
    }


def _detect_features(lowered: str) -> set[str]:
    groups = {
        "join": ["join", "merge", "match", "lookup", "mapping relationship"],
        "groupby": ["group", "aggregate", "average", "mean", "sum", "count", "median", "min", "max"],
        "pivot": [
            "pivot",
            "wide",
            "column index",
            "row index",
            "into columns",
            "to columns",
            "column dimension",
            "row dimension",
        ],
        "sort": ["sort", "top", "highest", "lowest", "ascending", "descending"],
        "fill": ["fill", "missing", "null", "nan", "unknown", "fallback"],
        "numeric": ["round", "decimal", "z-score", "z score", "standardize", "normalize", "percentage"],
        "string": ["split", "format", "concat", "combine", "uppercase", "lowercase", "delimiter"],
        "date_time": ["date", "datetime", "time", "year", "month"],
        "excel_formula_compat": [
            "ifna",
            "xlookup",
            "filter(",
            "unique(",
            "aggregate",
            "dynamic array",
            "array formula",
            "index(",
            "match(",
        ],
        "workbook_lookup": ["lookup", "index", "match", "return the value", "based on", "matching"],
        "workbook_count": ["count how many", "number of", "countif", "countifs", "operates in", "> 0"],
        "workbook_block_sort": ["block", "blank row", "sort only", "within each block", "separated by"],
        "workbook_word_pair": ["pairs of words", "same length", "non-", "replaced by the same vowel", "do not duplicate word"],
        "workbook_weighted_average": ["weighted average", "sample file", "reference"],
        "fuzzy_key": [
            "ignore case",
            "case differences",
            "leading zeros",
            "ignore spaces",
            "spaces and case",
            "±1",
            "+/-1",
            "error range",
            "format differences",
        ],
        "vertical_concat": [
            "vertically concatenate",
            "vertical concatenate",
            "vertically merge",
            "vertical merge",
            "append new rows",
            "add new rows",
            "add these rows",
            "new row information",
            "new record information",
        ],
        "horizontal_concat": [
            "horizontally concatenate",
            "horizontal concatenate",
            "merge by columns",
            "by index position",
            "index position",
            "column-wise",
            "axis=1",
        ],
        "positional_reorder": [
            "swap the positions",
            "swap positions",
            "1st column",
            "2nd column",
            "3rd column",
            "5th column",
            "8th column",
            "first 10 rows",
            "last 10 rows",
            "first 100 rows",
            "sort column names",
        ],
        "rule_table": [
            "column_order",
            "sort_rules",
            "aggregation rules",
            "error correction rules",
            "column swapping rules",
            "row sorting rules",
            "field list",
            "provided in input",
        ],
        "formula": ["formula", "calculate", "excel function", "dynamic array"],
        "style": ["style", "formatting", "font", "fill color", "border", "number format"],
        "range": ["range", "cell", "row", "column", "sheet"],
    }
    features = set()
    for feature, needles in groups.items():
        if any(needle in lowered for needle in needles):
            features.add(feature)
    return features


def _rit_multirule_lessons(features: set[str]) -> list[str]:
    lessons = [
        "Build a numbered rule ledger first: r1, r2, ... must each bind to the exact public rule result and grain.",
        "A later reference to 'the result of Rule N' must use that intermediate DataFrame, not the original input.",
        "Create a file-use ledger for every declared input file. Inspect each file enough to decide whether it is used, unused, or ambiguous; do not silently ignore a declared input with key columns overlapping the current result.",
        "Track column lifecycle by rule order: current-result columns first, merge payload columns when introduced, later materialized helper fields at the later rule step, then pivot/generated columns.",
        "When a rule says to add a new target column based on a source-table field, explicitly assign or rename the source field to the requested target name before any downstream sort, projection, or formula uses it.",
        "When final instruction says output all columns, it means all columns of the final current result after public transformations, not temporary helper keys.",
        "The final script artifact must be raw executable Python, not a Markdown fenced code block.",
        "When a rule says to convert/map/standardize a field's values, overwrite that public field in the current result unless a separate output column is explicitly named.",
        "If later rules append same-schema rows into a current result whose public fields were already mapped, corrected, formatted, or standardized, treat the appended rows as entering the current-result schema: run the same public transformations on those overwritten fields before concat unless the task explicitly says to append raw literal records.",
        "If the final instruction does not list output columns, infer the final current-result schema from rule lifecycle: deleted columns stay deleted, overwritten columns keep their original position, and newly created columns append at the step where they are created.",
        "Before writing require_columns or assertions, bind each referenced column to the table where it is public at that step. A later rule can use columns already carried in the current rN result; do not require a newly joined right input to contain those current-result columns.",
        "Reserve hard assertions for execution-critical errors and final artifact invariants; record intermediate entity-resolution row-count assumptions as diagnostics so independent final outputs are not blocked.",
    ]
    if "fill" in features:
        lessons.append("After filling nullable source columns, verify those cleaned columns stay filled after later filters, joins, and final projection; do not let chained pandas inplace operations leave nulls in the final output.")
        lessons.append("When a cleaned nullable string Series is filled from a numeric or mixed-type lookup result, use object dtype for the fill expression so pandas StringArray does not reject non-string mapped values.")
    if "join" in features:
        lessons.extend(
            [
                "Preserve public join cardinality. Do not semi-join, occurrence-pair, deduplicate, or force one-to-one validation unless public wording proves it.",
                "For wording like 'when keys match' or 'matched records', use an inner join by default. Use left join only when the task explicitly says keep unmatched left/current rows and fill new columns.",
                "Before each merge, record left rows, right key uniqueness, expected how, key columns, and whether right payload columns with overlapping names need explicit coalesce/selection.",
                "When public wording says keep all right-side columns except the join key, keep the right key available for pd.merge and let pandas retain one key column; do not drop the join key before calling merge.",
                "When a later rule says to add a named column from a right table to the current result, treat it as current-row payload augmentation: use a left join from the current result unless public text explicitly says keep only matched rows.",
                "When a later merge says retain all columns from the left/current result plus named columns from the right result/table, final output order is the left-result columns followed by exactly those named right payload columns; do not require or output unrequested right-side intermediate summary columns.",
                "For semantic-key merges where public text says names or formats may differ, choose keys by normalized value overlap and meaning, record the key map, and inspect unmatched rates before downstream rules.",
                "When a merge needs temporary normalized/helper keys, exclude those helper keys from the right payload projection; each merge key should appear only once on the right side.",
                "For public keep-all-columns merges with overlapping non-key names, preserve pandas default _x/_y suffixes unless exact suffix names are requested.",
                "For public keep-all-columns merges where matching keys have different public names, preserve the right-side key alias as a normal output column unless the task explicitly says to drop it.",
                "After merging tables with overlapping non-key columns, bind later comparisons to the actual suffixed columns. For tolerance checks such as year_left versus year_right, use year_x/year_y or explicit suffixes; the unsuffixed base column no longer exists.",
                "For multi-branch merges that say retain all columns but do not say matched records only, do not default to inner join. Preserve branch-only rows with an outer-style merge, carry public key fields needed for right-only rows, and suffix overlapping right-branch payload columns by the branch/rule role.",
                "After a keep-all-columns merge creates overlapping metric columns, bind later sort/filter rules to the column variant produced by the referenced current result, not blindly to the leftmost same-named column.",
                "If a rule maps or standardizes a column and a later rule uses that same semantic field as a lookup/default key, use the current transformed field by default. Keep a temporary raw-key copy only when public wording says original/raw value or the public lookup table key domain visibly matches raw values.",
                "If a mapping table first converts a current-result field from source labels to standard codes and a later rule adds another payload field from that same mapping table, join the later payload on the standard-code/target column, not the original source-label column.",
                "If a later rule fills missing values in a column after a merge and the right table also has that column, carry the right-side variant through the merge; resolve/coalesce both variants before fill/group/sum instead of projecting the right variant away.",
                "After each pandas merge, bind downstream references to the actual resulting column names. One-sided payload columns stay unsuffixed; do not carry ghost suffixes such as _x/_y/_rN across unrelated merge steps.",
            ]
        )
    if "fuzzy_key" in features:
        lessons.append("For public fuzzy-key matching, create explicit normalized helper keys only for the stated tolerance (case, spaces, leading zeros, date/year window, or format), check unmatched rates, merge on helpers, and drop helpers before output.")
        lessons.append("For entity matching with an error range or tolerance, inspect candidate multiplicity per current row. If multiple right-side candidates pass the tolerance, choose the nearest candidate with a deterministic tie-break unless the public task explicitly asks to duplicate all matching pairs.")
        lessons.append("For exact name/string matches that only ignore case and leading/trailing whitespace, trim the final key and casefold it, but do not strip components, collapse internal spaces, or apply broader whitespace normalization unless the public text says to ignore internal spaces.")
    if "groupby" in features:
        lessons.append("When public wording says group by keys while retaining all original columns and does not name aggregate metrics, keep the row population and use key-based ordering/blocking; do not reduce to one row per group with first-value aggregation.")
        lessons.append("Groupby grain is sticky: after a public groupby summary, do not expand back to original rows unless the task says annotate/retain each row. If a later rule maps/transforms a non-key column after the groupby, carry that column through with a stable first-value aggregation and record the dependency.")
        lessons.append("For groupby count steps followed by output-all, top-k, or sorting on pre-existing metrics, keep representative context columns with an explicit first/compatible aggregation; do not collapse to only group keys plus count unless the public task says only those columns remain.")
        lessons.append("When a groupby summary is followed by a merge, append-new-rows step, or final 'output all columns', define first/compatible aggregations for descriptor columns that must survive the final schema; do not let identifiers or category-band fields disappear and later reappear as nulls.")
        lessons.append("If two inputs are grouped separately by the same key and the public output has one copy of the metric columns, merge summaries by key and combine same-named metrics row-wise instead of stacking duplicate key rows.")
        lessons.append("For aggregate aliases, prefer public source-column suffix forms such as source_avg over prose-like average_source when the task asks for average/mean of a raw source column and does not explicitly name headers.")
        lessons.append("For public mode aggregations, compute the mode within each current group after the stated filters and cleaning; if multiple modes exist and no tie rule is given, use a deterministic first mode after pandas' mode ordering and preserve the intended dtype/display.")
        lessons.append("When a public groupby count/sum-of-count summary is merged back to a current entity table, unmatched count metric rows mean zero occurrences for that entity; fill named *_count/count metrics with 0 unless the task explicitly says to preserve missing.")
        lessons.append("For public pivot/group summaries, do not force groupby(sort=False) unless the task asks to preserve original/current order; let grouped-key order provide deterministic tie order before explicit public sort/rank steps.")
    if "pivot" in features:
        lessons.append("For count pivots, zero-fill missing cells inside the pivot matrix; preserve all-null right-branch rows after a later left merge. For conditional counts such as success=True, filter/count positive rows before pivot so zero-only column domains are not invented.")
        lessons.append("When a rule transforms a grouping/category field into columns and names a value metric such as count/total/score, keep unrelated aggregate metrics as row attributes; do not turn metric names into rows unless the public task says metrics are the row dimension. Reset index after ordering groups before assigning row-wise pivot values.")
        lessons.append("For pivots after a multi-metric groupby, only the named pivot value metric becomes dynamic columns. Other aggregate metrics remain row attributes/index columns; do not collapse all groups into one record-count row and drop the non-pivot metrics.")
    if "fill" in features:
        lessons.append(
            "Compute fill/replacement statistics from the public population exactly as stated. "
            "If the instruction says median/mean of the column, use that full column; exclude abnormal/non-anomalous rows only when the public text explicitly says to."
        )
        lessons.append(
            "For abnormal/invalid/out-of-range replacement, bind the statistic phrase literally: 'median/mean of that column' means the full source column, while 'median/mean of valid/non-anomalous/non-outlier values' means exclude the marked abnormal rows."
        )
        lessons.append("After filling nullable source columns, verify those cleaned columns stay filled after later filters, joins, and final projection; do not let chained pandas inplace operations leave nulls in the final output.")
        lessons.append("When using Series.where to fill cleaned string values from a mapped numeric/mixed Series, cast the cleaned Series to object for that where call.")
    if "numeric" in features:
        lessons.append("Bind numeric conventions explicitly: rounding point, ddof, raw-vs-standardized value, percent scale, and dtype casts.")
        lessons.append("For count-like nonnegative metrics such as *_count used later in pivot/groupby sum, preserve both raw_count and transformed_count aliases; do not aggregate z-scored or min-max values unless the public task explicitly says the final aggregate should use the transformed metric.")
        lessons.append("For public piecewise formulas, implement the formula as deterministic Python over the named input column and apply the requested rounding exactly at the stated step.")
        lessons.append("If the public task says non-numeric values become 0, do not strip percent signs, units, or symbols before numeric conversion unless that conversion is explicitly requested.")
    if "string" in features:
        lessons.append("String split/format operations must be total over blank and single-token values; preserve null when all formatted components are missing.")
        lessons.append("For name split rules, bind columns to the public requested order rather than natural-name intuition. If a task says last_name then first_name, map the first token to last_name and the remaining text to first_name unless public evidence says otherwise.")
        lessons.append("When a rule says split a source column into new columns while keeping all other columns, treat the source column as replaced in-place by the new split columns at the source column position unless the public task explicitly says to keep the original source column too.")
        lessons.append("When a split/delete source field was also used as a semantic merge key, remove equivalent unsplit key aliases from the final projection while keeping the requested derived columns.")
        lessons.append("For public string-format rules such as 'A-B' or 'A/B' applied after appending null rows, apply the formatting rule to every current row unless the task says to keep formatted outputs null; do not silently skip rows with missing components.")
        lessons.append("For public string-format derived fields, check required component null masks before concatenation; do not embed literal nan/None text inside formatted strings.")
        lessons.append("When a public input gives source_columns, target_column, and format_template, reconstruct the target from the original source fields and preserve their visible whitespace.")
        lessons.append("If a source field is split into semantic components and a later rule refers back to the source field's groups, decide whether the public intent now means a derived component group; do not blindly group by the pre-split raw token.")
    if "date_time" in features:
        lessons.append("For date/year/time lifecycle rules, keep typed helper columns for sorting, range math, and year/month/day extraction, but write the public requested display format in the final output.")
        lessons.append("For ambiguous text dates or two-digit years, inspect public examples and use a consistent parser-to-display pipeline; do not hard-code century correction unless the public task specifies it.")
        lessons.append("When a rule splits birth-death years, dates, or datetimes into components, coerce numeric/date helper values explicitly before age/span calculations and keep unknown or living sentinel behavior exactly as stated.")
    if "join" in features or "fill" in features:
        lessons.append("For explicit literal append rows, let pandas concat align the union schema; public literal fields absent from the previous result become new columns with nulls on existing rows.")
    if "join" in features:
        lessons.append("For same-entity matches based on multiple public columns, use the full public composite key; normalize text keys for matching when public inputs contain case variants, but preserve requested display fields.")
        lessons.append("Treat 'matched results' as inner joins unless the task explicitly says to preserve all unmatched left rows. Column-priority wording controls overlapping columns, not row preservation.")
    if "vertical_concat" in features:
        lessons.append("For vertical concat/append of intermediate tables or new-record tables with different schemas, use row-wise concat with union columns in operation order; fill only columns whose public default rule is stated and preserve nulls elsewhere.")
        lessons.append("When appending new rows after earlier mapping, date formatting, numeric formatting, or value-standardization rules, canonicalize same-schema appended rows to the current-result schema before concatenating; do not append raw values into already transformed output columns.")
        lessons.append("When the appended table is described as new record/case information and provides its own fields, preserve those source-provided values by the row identifier; do not run earlier enrichment lookups over the appended rows just to fabricate derived fields absent from that append source.")
    if "horizontal_concat" in features:
        lessons.append("For horizontal concat or index-position merge, align by the current row order after all stated preceding operations, reset indexes on both sides, concat axis=1, and preserve left block columns before right block columns unless the task gives a later reorder.")
    if "positional_reorder" in features:
        lessons.append("For public positional row/column operations, materialize the current row and column order immediately before the operation; use iloc/explicit column-list swaps, then avoid extra sorting or projection until the next public rule requires it.")
    if "rule_table" in features:
        lessons.append("When an auxiliary input table defines column order, sort rules, swap pairs, aggregation fields/functions, or error-correction rules, read that public rule table and preserve its row order instead of guessing or hardcoding the operation.")
    if "sort" in features:
        lessons.append("When the final sort key has duplicate values, use a stable sort and preserve the previous public operation order; do not add secondary alphabetical tie-breakers unless the task says so. If suffixed variants exist, bind sorting to the exact public column name that survives the rule lifecycle.")
        lessons.append("For sequential sort rules like 'sort by A according to a priority table, then on that result sort by B', preserve the prior A/priority grouping order and sort within each group by B unless the task clearly says B becomes the global primary key.")
    return lessons


def _rit_multirule_checklist(features: set[str]) -> list[str]:
    checklist = [
        "Create variables named by rule number (`r1`, `r2`, ...) so code mirrors public rule order.",
        "Record semantic alias bindings for columns whose public names differ across rules before writing transformation code.",
        "Before final projection, bind human-readable field descriptions back to public column identifiers unless the task explicitly asks to rename headers.",
        "Before require_columns checks, record the source of every column used later: original input, carried current-result column, newly introduced right-table payload, or current row order for positional/index operations; reset indexes before horizontal concat.",
        "Before execution, assert the final script starts with Python code/imports and has no Markdown fences.",
        "For append/new-rows rules, first classify the append source: same current-result schema needs a canonicalize_appended_rows helper; new-record/source-provided rows need source-provenance preservation, source-provided values, and should not fabricate fields absent from the append source; do not run earlier enrichment lookups over source-provided new rows unless the task explicitly says to.",
        "Assert final output filename and projection after all transformations.",
    ]
    if "fill" in features:
        checklist.append("After final projection, assert columns filled by earlier rules no longer contain nulls unless the public output allows nulls.")
        checklist.append("If a StringDtype clean/fill path uses Series.where with mapped numeric/mixed values, cast the cleaned Series to object for the where call.")
    if "join" in features:
        checklist.append("For each join, assert required key columns exist and log/derive expected row-count bounds from public join type.")
        checklist.append("For same-meaning key merges, log the public key map and overlap/unmatched rates after any date/string normalization.")
        checklist.append("Before overwriting mapped/standardized key columns, preserve any raw key needed by later lookup/default rules.")
        checklist.append("Do not include a right-table payload column in merge(on=[...]) if that column is absent from the current left result; merge on the shared key first, then let the right table introduce payload fields.")
        checklist.append("For repeated use of the same mapping table, verify whether the current left key has already been transformed to the lookup target/code domain before joining later payload columns.")
        checklist.append("If a same-entity rule says based on multiple columns, bind every listed key before coding the merge; do not collapse a composite key to the first identifier.")
        checklist.append("Use inner joins for matched-result entity merges unless the public task explicitly says to preserve all left rows; keep-column priority is not a left-join instruction.")
        checklist.append("Do not create scratch merge blocks that pass a DataFrame variable as an unknown merge keyword or assign the current result to None; keep lookup preparation separate from the current-result DataFrame.")
        checklist.append("If a draft merge is commented as invalid and immediately rebuilt, delete the invalid placeholder before final_script so execution reaches the rebuilt implementation.")
        checklist.append("After each merge, assert the actual resulting columns before referencing suffixed names; one-sided payload fields should be referenced by their base names.")
    if "fuzzy_key" in features:
        checklist.append("For fuzzy-key joins, build named normalized helper keys for exactly the public tolerances and assert helper columns are removed before gt.csv.")
    if "groupby" in features:
        checklist.append("For each groupby, assert the output grain is the public group key set and named aggregate columns are adjacent after the keys.")
        checklist.append("Bind aggregate output names to public schema conventions: average of `x` should usually be `x_avg` unless the task explicitly names a different header.")
        checklist.append("If a groupby rule says retain all original columns without naming aggregate metrics, assert row count is unchanged and implement it as grouped ordering/blocking rather than aggregation.")
        checklist.append("If later rules merge, append rows, or output all columns, list descriptor columns that need first/compatible aggregation before coding the groupby.")
        checklist.append("After merging a count summary back into current rows, assert named count metrics have no nulls unless the public task asks for missing counts.")
        checklist.append("For pivot/group summaries without an order-preservation phrase, avoid groupby(sort=False); apply explicit public sort/rank rules after the summary.")
    if "pivot" in features:
        checklist.append("For each pivot, assert pivot source, row index, column index, value column, aggregation function, and generated column names.")
        checklist.append("If pivoting one aggregate metric into dynamic columns, assert non-pivot aggregate metrics are still present as row attributes or index columns in the final output.")
    if "sort" in features:
        checklist.append("Apply the final public sort after final projection, using stable sort and all listed sort keys/directions.")
        checklist.append("If a later public rule swaps row positions after sorting, do not apply another global sort after the swap.")
    if "string" in features:
        checklist.append("If a merge/format rule table exists, inspect its format_template and compare a few generated target strings against source field whitespace.")
        checklist.append("For formatted derived strings, assert rows with missing required components become missing output values or an explicitly requested fallback, never literal nan/None text.")
    if "date_time" in features:
        checklist.append("For date/year/time fields, assert parsed helper dtype for calculations/sorts and final display strings for requested output columns.")
    if "vertical_concat" in features:
        checklist.append("For vertical concat/new rows, assert final union columns follow operation order and no generated aggregate columns are silently dropped.")
    if "horizontal_concat" in features:
        checklist.append("For horizontal concat/index-position merge, preserve the current row order, assert both sides have the intended row count, and reset indexes before concatenating columns.")
    if "positional_reorder" in features:
        checklist.append("For positional row/column swaps, snapshot the before/after order and assert the named positions moved exactly as the public rule states.")
    if "rule_table" in features:
        checklist.append("For rule-table-driven operations, log the rule table rows used and assert the implemented columns/sort/aggregation/error-correction match those rows.")
    if "numeric" in features:
        checklist.append("If the task gives a named formula and rounding rule, recompute a boundary-row sample and assert the exact rounded value before finalizing.")
        checklist.append("When non-numeric values map to 0, inspect whether symbols like percent signs should stay non-numeric; only parse them if public text asks for percentage/unit handling.")
    if "fill" in features:
        checklist.append("After final projection, assert columns filled by earlier rules no longer contain nulls unless the public output allows nulls.")
    return checklist


def _rit_repair_bias(features: set[str]) -> list[str]:
    bias = ["If code executes but fails a semantic blocker, patch the smallest rule section or final projection only."]
    if "join" in features:
        bias.append("For MergeError or wrong row count, repair cardinality and key binding before touching later aggregation.")
    if "pivot" in features:
        bias.append("For pivot schema/value errors, repair population, pivot source, and fill timing before broad rewrite.")
    if "numeric" in features:
        bias.append("For near numeric mismatches, inspect formula scale and rounding timing before changing joins.")
    return bias


def _spreadsheet_lessons(features: set[str]) -> list[str]:
    lessons = [
        "First choose a workbook route from public evidence: formula route, value route, style route, range-copy route, or mixed route.",
        "Inspect actual sheets, used ranges, formulas, merged cells, styles, and nearby template cells before editing.",
        "If the public workbook contains an Expected/example/template sheet and the task mentions an example, inspect it as a public template for the target sheet/range before guessing transformations.",
        "Preserve exact public workbook labels and headers from the target/template range, including pluralization, punctuation, casing, and spacing. Do not singularize or rewrite headers just because the prose uses a nearby phrase.",
        "If the instruction asks for a lookup, count, filter result, or extracted list but does not require formulas in the final cells, prefer writing computed values into the target range. Use formulas only when the instruction explicitly asks for formulas or the target template clearly requires formula cells.",
        "Write only the public target region; preserve workbook structure, sheet names, formulas, styles, and unrelated cells.",
        "When the target range includes unused sample/template rows, leave truly unused output cells blank rather than filling totals or helper numeric columns with 0.",
        "When appending rows to an existing workbook table whose first column is an ordinal/index-like field (ITEM, No., ID only if it is visibly sequential), continue the target table sequence instead of copying the source row's ordinal.",
        "When public wording says zero values should display as a dash/hyphen, keep the underlying cell value numeric 0 and use Excel number_format for display; do not write literal '-' into numeric/formula columns.",
        "When public wording says 0s should display as blanks, keep those target cells blank instead of filling missing workbook values with numeric 0.",
        "Save a real output workbook named output.xlsx under output_path_dir and rely on deterministic Excel COM recalculation after finalization when formulas are written.",
    ]
    if "formula" in features:
        lessons.extend(
            [
                "If the task asks for formulas or the target region contains formula patterns, write simple Excel-compatible formulas rather than cached values.",
                "Derive formula references from neighboring/template formulas and target coordinates; keep relative references consistent when filling ranges.",
                "Avoid dynamic-array or newer functions that may be saved as _xlfn/_xludf and fail recalculation in the benchmark environment, such as IFNA, XLOOKUP, FILTER, UNIQUE, and AGGREGATE, unless the public template already uses them successfully. Prefer compatibility patterns such as IF(ISNA(MATCH(...)), fallback, value) or compute values directly.",
            ]
        )
    if "excel_formula_compat" in features:
        lessons.append("Before finalizing workbook formulas, scan generated formulas for _xlfn/_xludf-prone functions and replace them with older INDEX/MATCH/IF/ISNA formulas or deterministic computed values.")
    if "workbook_lookup" in features:
        lessons.append("For workbook lookups, bind every lookup axis from public headers and row labels before coding: target row item, selected column/date/category header, match conditions, fallback string, and whether the requested output is the matched source item or a payload value.")
        lessons.append("Fallback literals in workbook outputs are case-sensitive. Preserve the exact public spelling and capitalization such as NEW vs New, blank vs empty string, and dash vs hyphen display.")
        lessons.append("For workbook interval/range lookups, do not automatically discard source rows with a blank lower or upper bound. Inspect whether the public range table is contiguous and whether blank bounds mean open-ended intervals; use -infinity/+infinity for blank bounds only when public workbook structure, neighboring formulas, or visible examples support it.")
        lessons.append("Excel-style text lookups such as MATCH/VLOOKUP are case-insensitive by default. For workbook lookup tasks, use exact visible values when they match, but fall back to trimmed/casefolded matching when public workbook labels differ only by capitalization, accents, or harmless spacing.")
    if "workbook_count" in features:
        lessons.append("For workbook count tasks over tables, first determine table orientation from headers. Count over the explicitly named table and entity, not over whatever values happen to be near the answer cells.")
        lessons.append("When the task says count countries/items mentioned in Table-1 where an entity has values in Table-2, map the entity and country axes across the two public tables before counting; do not count visible values across the answer row unless that row is proven to be the source table.")
    if "workbook_block_sort" in features:
        lessons.append("For blank-row-separated block sorting, detect each block from nonblank rows, sort entire rows within each block by the evaluated numeric key, preserve exactly one blank separator row, and keep formulas/styles with their moved rows.")
        lessons.append("If a workbook sort key column contains formulas or text-stored formulas, compute or recalculate the key values before sorting. Do not sort by formula strings or treat formula cells as missing numeric keys.")
    if "workbook_word_pair" in features:
        lessons.append("For word-pair pattern tasks, compare original equal-length words position-by-position. Do not sort letters or solve an anagram problem. Non-target letters must match in the same positions, and the changed positions must be exactly the stated replacement rule.")
        lessons.append("For S-to-vowel word-pair tasks, orient output pairs with the S-containing source word first and the vowel-replaced word second, then sort rows case-insensitively by the visible output columns.")
        lessons.append("For workbook word-list tasks, bind the public source dictionary/list range before collecting candidates. Exclude target/output ranges, existing answer columns, sorted-letter helper columns, and previously generated pair columns from the candidate word pool.")
    if "workbook_weighted_average" in features:
        lessons.append("For weighted-average workbook tasks with a sample/reference region, inspect the sample/template orientation and compute each requested row/column separately. Do not write one global weighted-average formula into every target row unless the public template proves the aggregate is shared.")
    if "range" in features:
        lessons.append("Treat answer-region shape as a contract: target cells, header rows, total rows, and spacer columns are different roles.")
    if "style" in features:
        lessons.append("When style is requested or target cells have templates, copy number format, fill, font, alignment, border, and protection from the closest public template.")
    if "fill" in features:
        lessons.append("For workbook blanks/errors, distinguish blank cell, zero, formula empty string, and missing cached formula result.")
    return lessons


def _spreadsheet_checklist(features: set[str]) -> list[str]:
    checklist = [
        "Use openpyxl to inspect workbook metadata and target sheets before writing.",
        "Check whether public Expected/example/template sheets define the intended target range shape and values.",
        "Choose value_route vs formula_route explicitly. If formulas are not required, assert target values are concrete cached values, not unsupported formula strings.",
        "After writing, assert target sheet exists and intended cells/ranges were changed.",
        "If target rows are appended and the first target column is sequential, assert the appended ordinal continues from the previous target row.",
        "If zero-as-dash display is requested, assert numeric target cells remain numeric 0 with a dash-displaying number format, not string '-'.",
        "If zero-as-blank display is requested, assert target blanks stay blank and are not created by fillna(0).",
        "Save exactly output.xlsx under output_path_dir for workbook tasks.",
        "Do not delete or recreate sheets unless public task explicitly asks.",
    ]
    if "formula" in features:
        checklist.append("Assert formula cells start with '=' and are placed in the public target cells.")
        checklist.append("Assert formulas do not contain _xlfn, _xludf, IFNA, XLOOKUP, FILTER, UNIQUE, or AGGREGATE unless the public workbook template already uses that function and it recalculates successfully.")
        checklist.append("Assert the generated formulas are ordinary formulas Excel can recalculate after save. Do not write CSE/array formulas as plain strings; compute target values instead when the only reliable public solution requires an array formula cache.")
    if "workbook_lookup" in features:
        checklist.append("Assert lookup conditions, selected header/date/category, fallback text, and payload-vs-source-item choice are all bound before code generation.")
        checklist.append("Assert fallback literal casing matches the public instruction or workbook template exactly.")
    if "workbook_block_sort" in features:
        checklist.append("Assert blank-separated block boundaries, sort key column, descending/ascending flag, and whole-row movement before saving.")
        checklist.append("Assert formula sort keys have numeric evaluated keys before rows are reordered.")
    if "workbook_word_pair" in features:
        checklist.append("Assert the word-pair comparator uses original positional characters and final case-insensitive sorting of the two-column result range.")
        checklist.append("Assert output pair direction follows the public transformation direction, such as S-word first and vowel-replacement word second.")
        checklist.append("Assert the candidate word pool comes only from the public source dictionary/list range and not from target or helper columns.")
    if "workbook_weighted_average" in features:
        checklist.append("Assert each target row/column weighted-average formula or value is derived from the corresponding public sample/template row.")
    if "style" in features:
        checklist.append("Assert style-bearing target cells preserve or copy intended number formats/styles.")
    return checklist


def _spreadsheet_repair_bias(features: set[str]) -> list[str]:
    bias = ["Repair workbook tasks by editing the smallest target range, not regenerating the workbook."]
    if "formula" in features:
        bias.append("If formula/cache evidence is weak, fix formula placement/reference pattern; Excel recalculation is deterministic postprocess.")
    if "range" in features:
        bias.append("If output range is shifted, repair anchor cell and dimensions before changing formulas/values.")
    return bias


def _single_table_lessons(features: set[str]) -> list[str]:
    lessons = [
        "Prefer a compact direct pandas transform with explicit final projection.",
        "Keep temporary helper columns private and remove them before output.",
    ]
    if "sort" in features:
        lessons.append("For top/sort tasks, sort before limiting and preserve stable tie behavior unless public text says otherwise.")
    if "numeric" in features:
        lessons.append("Make rounding and numeric dtype conversion explicit at the final value-production step.")
    return lessons


def _single_table_checklist(features: set[str]) -> list[str]:
    checklist = ["Assert required input columns exist and final output file name is correct."]
    if "sort" in features:
        checklist.append("Assert final output is sorted by all public keys/directions.")
    return checklist


def _profile_summary(data_profiling: dict[str, Any]) -> str:
    if not isinstance(data_profiling, dict) or not data_profiling:
        return ""
    table_count = len(data_profiling)
    column_count = 0
    for profile in data_profiling.values():
        columns = profile.get("columns") if isinstance(profile, dict) else None
        if isinstance(columns, dict):
            column_count += len(columns)
        elif isinstance(columns, list):
            column_count += len(columns)
    if not column_count:
        return ""
    return f"Public profile available for {table_count} inputs and about {column_count} columns; use these names exactly."


def _dedupe(items: list[str]) -> list[str]:
    seen = set()
    result = []
    for item in items:
        if item in seen:
            continue
        seen.add(item)
        result.append(item)
    return result
