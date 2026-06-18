from __future__ import annotations

import re
from typing import Any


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

    return {
        "schema_version": "dataflow.sdk_experience_replay.v1",
        "family": family,
        "detected_features": sorted(features),
        "sdk_control_plan": control_plan,
        "lessons": _dedupe(lessons)[:20],
        "preflight_checklist": _dedupe(checklist)[:14],
        "repair_bias": _dedupe(repair_bias)[:8],
        "forbidden": [
            "do not use gold, evaluator output, hidden answers, or task-id-specific logic",
            "do not copy expected values into code; derive from public inputs or public task text",
            "do not broaden repair when a localized blocker identifies the failure",
        ],
    }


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
        "pivot": ["pivot", "wide", "column index", "row index"],
        "sort": ["sort", "top", "highest", "lowest", "ascending", "descending"],
        "fill": ["fill", "missing", "null", "nan", "unknown", "fallback"],
        "numeric": ["round", "decimal", "z-score", "z score", "standardize", "normalize", "percentage"],
        "string": ["split", "format", "concat", "combine", "uppercase", "lowercase", "delimiter"],
        "date_time": ["date", "datetime", "time", "year", "month"],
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
        "Track column lifecycle by rule order: current-result columns first, merge payload columns when introduced, later materialized helper fields at the later rule step, then pivot/generated columns.",
        "When final instruction says output all columns, it means all columns of the final current result after public transformations, not temporary helper keys.",
        "When a rule says to convert/map/standardize a field's values, overwrite that public field in the current result unless a separate output column is explicitly named.",
        "If the final instruction does not list output columns, infer the final current-result schema from rule lifecycle: deleted columns stay deleted, overwritten columns keep their original position, and newly created columns append at the step where they are created.",
        "Reserve hard assertions for execution-critical errors and final artifact invariants; record intermediate entity-resolution row-count assumptions as diagnostics so independent final outputs are not blocked.",
    ]
    if "join" in features:
        lessons.extend(
            [
                "Preserve public join cardinality. Do not semi-join, occurrence-pair, deduplicate, or force one-to-one validation unless public wording proves it.",
                "For wording like 'when keys match' or 'matched records', use an inner join by default. Use left join only when the task explicitly says keep unmatched left/current rows and fill new columns.",
                "Before each merge, record left rows, right key uniqueness, expected how, key columns, and whether right payload columns with overlapping names need explicit coalesce/selection.",
                "For semantic-key merges where public text says names or formats may differ, choose keys by normalized value overlap and meaning, record the key map, and inspect unmatched rates before downstream rules.",
                "For public keep-all-columns merges with overlapping non-key names, preserve pandas default _x/_y suffixes unless exact suffix names are requested.",
                "For multi-branch merges that say retain all columns but do not say matched records only, do not default to inner join. Preserve branch-only rows with an outer-style merge, carry public key fields needed for right-only rows, and suffix overlapping right-branch payload columns by the branch/rule role.",
                "After a keep-all-columns merge creates overlapping metric columns, bind later sort/filter rules to the column variant produced by the referenced current result, not blindly to the leftmost same-named column.",
                "If a rule maps or standardizes a column and a later rule uses that same semantic field as a lookup/default key, use the current transformed field by default. Keep a temporary raw-key copy only when public wording says original/raw value or the public lookup table key domain visibly matches raw values.",
            ]
        )
    if "fuzzy_key" in features:
        lessons.append("For public fuzzy-key matching, create explicit normalized helper keys only for the stated tolerance (case, spaces, leading zeros, date/year window, or format), check unmatched rates, merge on helpers, and drop helpers before output.")
    if "groupby" in features:
        lessons.append("Groupby grain is sticky: after a public groupby summary, do not expand back to original rows unless the task says annotate/retain each row. If a later rule maps/transforms a non-key column after the groupby, carry that column through with a stable first-value aggregation and record the dependency.")
        lessons.append("If two inputs are grouped separately by the same key and the public output has one copy of the metric columns, merge summaries by key and combine same-named metrics row-wise instead of stacking duplicate key rows.")
        lessons.append("For public mode aggregations, compute the mode within each current group after the stated filters and cleaning; if multiple modes exist and no tie rule is given, use a deterministic first mode after pandas' mode ordering and preserve the intended dtype/display.")
    if "pivot" in features:
        lessons.append("For count pivots, zero-fill missing cells inside the pivot matrix; preserve all-null right-branch rows after a later left merge. For conditional counts such as success=True, filter/count positive rows before pivot so zero-only column domains are not invented.")
    if "fill" in features:
        lessons.append(
            "Compute fill/replacement statistics from the public population exactly as stated. "
            "If the instruction says median/mean of the column, use that full column; exclude abnormal/non-anomalous rows only when the public text explicitly says to."
        )
        lessons.append("After filling nullable source columns, verify those cleaned columns stay filled after later filters, joins, and final projection; do not let chained pandas inplace operations leave nulls in the final output.")
    if "numeric" in features:
        lessons.append("Bind numeric conventions explicitly: rounding point, ddof, raw-vs-standardized value, percent scale, and dtype casts.")
        lessons.append("For public piecewise formulas, implement the formula as deterministic Python over the named input column and apply the requested rounding exactly at the stated step.")
    if "string" in features:
        lessons.append("String split/format operations must be total over blank and single-token values; preserve null when all formatted components are missing.")
        lessons.append("When a public input gives source_columns, target_column, and format_template, reconstruct the target from the original source fields and preserve their visible whitespace.")
        lessons.append("If a source field is split into semantic components and a later rule refers back to the source field's groups, decide whether the public intent now means a derived component group; do not blindly group by the pre-split raw token.")
    if "date_time" in features:
        lessons.append("For date/year/time lifecycle rules, keep typed helper columns for sorting, range math, and year/month/day extraction, but write the public requested display format in the final output.")
        lessons.append("When a rule splits birth-death years, dates, or datetimes into components, coerce numeric/date helper values explicitly before age/span calculations and keep unknown or living sentinel behavior exactly as stated.")
    if "join" in features or "fill" in features:
        lessons.append("For explicit literal append rows, let pandas concat align the union schema; public literal fields absent from the previous result become new columns with nulls on existing rows.")
    if "vertical_concat" in features:
        lessons.append("For vertical concat/append of intermediate tables or new-record tables with different schemas, use row-wise concat with union columns in operation order; fill only columns whose public default rule is stated and preserve nulls elsewhere.")
    if "horizontal_concat" in features:
        lessons.append("For horizontal concat or index-position merge, align by the current row order after all stated preceding operations, reset indexes on both sides, concat axis=1, and preserve left block columns before right block columns unless the task gives a later reorder.")
    if "positional_reorder" in features:
        lessons.append("For public positional row/column operations, materialize the current row and column order immediately before the operation; use iloc/explicit column-list swaps, then avoid extra sorting or projection until the next public rule requires it.")
    if "rule_table" in features:
        lessons.append("When an auxiliary input table defines column order, sort rules, swap pairs, aggregation fields/functions, or error-correction rules, read that public rule table and preserve its row order instead of guessing or hardcoding the operation.")
    if "sort" in features:
        lessons.append("When the final sort key has duplicate values, use a stable sort and preserve the previous public operation order; do not add secondary alphabetical tie-breakers unless the task says so. If suffixed variants exist, bind sorting to the exact public column name that survives the rule lifecycle.")
    return lessons


def _rit_multirule_checklist(features: set[str]) -> list[str]:
    checklist = [
        "Create variables named by rule number (`r1`, `r2`, ...) so code mirrors public rule order.",
        "Record semantic alias bindings for columns whose public names differ across rules before writing transformation code.",
        "Assert final output filename and projection after all transformations.",
    ]
    if "join" in features:
        checklist.append("For each join, assert required key columns exist and log/derive expected row-count bounds from public join type.")
        checklist.append("For same-meaning key merges, log the public key map and overlap/unmatched rates after any date/string normalization.")
        checklist.append("Before overwriting mapped/standardized key columns, preserve any raw key needed by later lookup/default rules.")
    if "fuzzy_key" in features:
        checklist.append("For fuzzy-key joins, build named normalized helper keys for exactly the public tolerances and assert helper columns are removed before gt.csv.")
    if "groupby" in features:
        checklist.append("For each groupby, assert the output grain is the public group key set and named aggregate columns are adjacent after the keys.")
    if "pivot" in features:
        checklist.append("For each pivot, assert pivot source, row index, column index, value column, aggregation function, and generated column names.")
    if "sort" in features:
        checklist.append("Apply the final public sort after final projection, using stable sort and all listed sort keys/directions.")
    if "string" in features:
        checklist.append("If a merge/format rule table exists, inspect its format_template and compare a few generated target strings against source field whitespace.")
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
        "Write only the public target region; preserve workbook structure, sheet names, formulas, styles, and unrelated cells.",
        "When appending rows to an existing workbook table whose first column is an ordinal/index-like field (ITEM, No., ID only if it is visibly sequential), continue the target table sequence instead of copying the source row's ordinal.",
        "When public wording says zero values should display as a dash/hyphen, keep the underlying cell value numeric 0 and use Excel number_format for display; do not write literal '-' into numeric/formula columns.",
        "When public wording says 0s should display as blanks, keep those target cells blank instead of filling missing workbook values with numeric 0.",
        "Save a real output workbook named output.xlsx under output_path_dir and rely on deterministic Excel COM recalculation after finalization when formulas are written.",
    ]
    if "formula" in features:
        lessons.extend(
            [
                "If the task asks for formulas or the target region contains formula patterns, write formulas rather than cached values.",
                "Derive formula references from neighboring/template formulas and target coordinates; keep relative references consistent when filling ranges.",
            ]
        )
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
        "After writing, assert target sheet exists and intended cells/ranges were changed.",
        "If target rows are appended and the first target column is sequential, assert the appended ordinal continues from the previous target row.",
        "If zero-as-dash display is requested, assert numeric target cells remain numeric 0 with a dash-displaying number format, not string '-'.",
        "If zero-as-blank display is requested, assert target blanks stay blank and are not created by fillna(0).",
        "Save exactly output.xlsx under output_path_dir for workbook tasks.",
        "Do not delete or recreate sheets unless public task explicitly asks.",
    ]
    if "formula" in features:
        checklist.append("Assert formula cells start with '=' and are placed in the public target cells.")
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
