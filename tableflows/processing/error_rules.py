from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Iterable


@dataclass(frozen=True)
class ErrorRule:
    """Auditable, benchmark-agnostic rule derived from public failure modes."""

    name: str
    capability: str
    description: str
    applies_when: list[str]
    rule: str
    preconditions: list[str]
    postconditions: list[str]
    forbidden_when: list[str]
    failure_codes: list[str] = field(default_factory=list)
    plan_step_ids: list[str] = field(default_factory=list)
    contract_refs: list[str] = field(default_factory=list)
    source: str = "p4.builtin_public_error_rule"
    public_contract_only: bool = True

    def to_context(self) -> dict[str, Any]:
        return asdict(self)


BUILTIN_ERROR_RULES: tuple[ErrorRule, ...] = (
    ErrorRule(
        name="join_cardinality_bounds",
        capability="join_cardinality",
        description="Use public row counts and key uniqueness hints to catch accidental join expansion or row loss.",
        applies_when=[
            "task_contract.operation_hints.join is true",
            "PlanIR contains apply_join",
            "public validator reports a join cardinality failure",
        ],
        rule=(
            "A join output must not exceed the cartesian product bound. "
            "A left join must not drop left rows unless a later public row-reduction step is planned. "
            "A left join with a unique right key should equal the left row count. "
            "An inner join with a unique key on either side should not exceed min(left_rows, right_rows)."
        ),
        preconditions=[
            "Know left and right input row counts from WorkbookProfile.",
            "Resolve join type and join keys from TaskContract or workbook inspection.",
            "Check whether later filter/top_k/groupby/deduplicate steps intentionally reduce rows.",
        ],
        postconditions=[
            "JOIN_CARTESIAN_BOUND_EXCEEDED is absent.",
            "Left join row count is not lower than the left table row count when strict preservation is allowed.",
            "Left join row count equals the left table row count when the right key is unique.",
            "INNER_JOIN_UNIQUE_KEY_BOUND_EXCEEDED is absent when either side key is unique.",
        ],
        forbidden_when=[
            "Instruction explicitly asks for many-to-many expansion.",
            "Instruction explicitly asks to keep only matching rows.",
            "A later PlanIR step intentionally reduces rows.",
        ],
        failure_codes=[
            "JOIN_CARTESIAN_BOUND_EXCEEDED",
            "LEFT_JOIN_ROW_COUNT_TOO_LOW",
            "LEFT_JOIN_UNIQUE_RIGHT_ROW_COUNT_MISMATCH",
            "INNER_JOIN_UNIQUE_KEY_BOUND_EXCEEDED",
        ],
        plan_step_ids=["apply_join"],
        contract_refs=["join_constraints", "join_cardinality_constraints"],
    ),
    ErrorRule(
        name="exact_output_schema_no_helpers",
        capability="schema_projection",
        description="Finalize output schema explicitly and remove accidental helper columns.",
        applies_when=[
            "task_contract.schema_constraints.exact_projection_requested is true",
            "public validator reports schema/helper-column failures",
        ],
        rule=(
            "The final artifact should contain exactly requested public columns when exact projection is requested, "
            "and should not leak pandas index, merge indicator, or scratch helper columns."
        ),
        preconditions=[
            "Map requested columns to real workbook columns before generating code.",
            "Separate requested derived columns from accidental helper columns.",
        ],
        postconditions=[
            "EXACT_SCHEMA_MISMATCH is absent.",
            "MENTIONED_COLUMNS_MISSING is absent.",
            "OUTPUT_HELPER_COLUMNS_PRESENT is absent.",
        ],
        forbidden_when=[
            "Instruction explicitly asks to preserve all original columns.",
            "Instruction explicitly requests a real column named like a helper column.",
        ],
        failure_codes=[
            "EXACT_SCHEMA_MISMATCH",
            "MENTIONED_COLUMNS_MISSING",
            "OUTPUT_HELPER_COLUMNS_PRESENT",
        ],
        plan_step_ids=["write_outputs"],
        contract_refs=["schema_constraints", "expected_output"],
    ),
    ErrorRule(
        name="stable_rank_then_limit",
        capability="ranking",
        description="Apply deterministic sorting before top-k truncation.",
        applies_when=[
            "task_contract.operation_hints.sort is true",
            "task_contract.operation_hints.top_k is true",
            "public validator reports ranking failures",
        ],
        rule="Sort with the requested direction and stable tie handling before applying top-k row reduction.",
        preconditions=[
            "Resolve sort columns and direction from TaskContract.",
            "Resolve k before truncating rows.",
        ],
        postconditions=[
            "SORT_ORDER_VIOLATION is absent.",
            "TOP_K_ROW_COUNT_EXCEEDED is absent.",
        ],
        forbidden_when=[
            "Instruction asks for random sampling or arbitrary rows.",
        ],
        failure_codes=["SORT_ORDER_VIOLATION", "TOP_K_ROW_COUNT_EXCEEDED"],
        plan_step_ids=["apply_sort", "apply_top_k"],
        contract_refs=["sort_constraints", "top_k_constraints"],
    ),
    ErrorRule(
        name="deduplicate_key_cardinality",
        capability="deduplication",
        description="Use public key hints and profile unique counts to verify deduplication tasks.",
        applies_when=[
            "task_contract.operation_hints.deduplicate is true",
            "PlanIR contains deduplicate_rows",
            "public validator reports deduplication failures",
        ],
        rule=(
            "For remove-duplicates tasks, drop duplicate rows by the public dedup key. "
            "When the workbook profile exposes the key unique count, the output row count should equal it."
        ),
        preconditions=[
            "Resolve dedup key columns from TaskContract.",
            "Preserve stable input order unless the instruction states another retention rule.",
            "Know key_unique_count_hint from WorkbookProfile when available.",
        ],
        postconditions=[
            "DUPLICATE_ROWS_REMAIN is absent for dedup key columns.",
            "DEDUP_ROW_COUNT_MISMATCH is absent when key_unique_count_hint is checkable.",
        ],
        forbidden_when=[
            "Instruction asks to flag duplicates without removing them.",
            "Instruction asks to keep all duplicate records.",
        ],
        failure_codes=["DUPLICATE_ROWS_REMAIN", "DEDUP_ROW_COUNT_MISMATCH"],
        plan_step_ids=["deduplicate_rows"],
        contract_refs=["dedup_constraints", "row_constraints"],
    ),
    ErrorRule(
        name="groupby_key_cardinality",
        capability="aggregation",
        description="Use public group key hints and profile unique counts to verify aggregation shape.",
        applies_when=[
            "task_contract.operation_hints.groupby is true",
            "PlanIR contains apply_groupby",
            "public validator reports groupby failures",
        ],
        rule=(
            "For groupby aggregation tasks, produce one row per public group key and use flat named "
            "aggregation columns. When the workbook profile exposes the group key unique count, "
            "the grouped output row count should equal it."
        ),
        preconditions=[
            "Resolve group key columns from TaskContract.",
            "Resolve aggregation value columns and functions from public task text.",
            "Know group_count_hint from WorkbookProfile when available.",
        ],
        postconditions=[
            "GROUPBY_KEY_DUPLICATES_REMAIN is absent for group key columns.",
            "GROUPBY_ROW_COUNT_MISMATCH is absent when group_count_hint is checkable.",
            "EXACT_SCHEMA_MISMATCH is absent when exact projection is requested.",
        ],
        forbidden_when=[
            "Instruction asks for row-level transforms rather than grouped summaries.",
            "Instruction asks to keep detailed rows alongside summary rows.",
        ],
        failure_codes=[
            "GROUPBY_KEY_DUPLICATES_REMAIN",
            "GROUPBY_ROW_COUNT_MISMATCH",
            "EXACT_SCHEMA_MISMATCH",
        ],
        plan_step_ids=["apply_groupby"],
        contract_refs=["groupby_constraints", "schema_constraints"],
    ),
    ErrorRule(
        name="artifact_write_safety",
        capability="artifact_safety",
        description="Write outputs under the output directory and keep raw inputs read-only.",
        applies_when=[
            "task_contract.expected_output.write_under_output_path_dir is true",
            "task_contract.allowed_mutation.may_modify_input_files is false",
            "public validator reports artifact safety failures",
        ],
        rule=(
            "Never overwrite raw input files. Write final artifacts under output_dir, "
            "with the requested suffix and readable table/workbook format."
        ),
        preconditions=[
            "Construct output paths from the provided output directory.",
            "Hash or otherwise treat raw input files as immutable before execution.",
        ],
        postconditions=[
            "OUTPUT_OUTSIDE_DIR is absent.",
            "INPUT_MUTATED is absent.",
            "OUTPUT_SUFFIX_MISMATCH is absent.",
            "OUTPUT_FILENAME_MISMATCH is absent when filename_hints are present.",
            "OUTPUT_FILE_COUNT_MISMATCH is absent when output_file_count_hint is present.",
            "OUTPUT_UNREADABLE is absent.",
        ],
        forbidden_when=[
            "Public task contract explicitly allows modifying input files.",
        ],
        failure_codes=[
            "OUTPUT_OUTSIDE_DIR",
            "INPUT_MUTATED",
            "OUTPUT_SUFFIX_MISMATCH",
            "OUTPUT_FILENAME_MISMATCH",
            "OUTPUT_FILE_COUNT_MISMATCH",
            "OUTPUT_UNREADABLE",
            "NO_OUTPUT_FILES",
            "MISSING_OUTPUT_FILE",
        ],
        plan_step_ids=["write_outputs", "apply_format_conversion"],
        contract_refs=["expected_output", "allowed_mutation"],
    ),
    ErrorRule(
        name="excel_range_grounding_before_edit",
        capability="excel_workbook_grounding",
        description="Inspect target workbook sheets and ranges before editing Excel cells, formulas, or formatting.",
        applies_when=[
            "task_contract.operation_hints.excel_range_inspection is true",
            "PlanIR contains inspect_excel_ranges",
            "task mentions sheet, cell, range, formula, or formatting semantics",
        ],
        rule=(
            "Before writing workbook output, inspect the public target sheet/range with formulas visible "
            "and preserve unrelated workbook content."
        ),
        preconditions=[
            "Identify available sheet names from WorkbookProfile.",
            "Resolve mentioned sheet names, cell refs, and range refs from TaskContract.",
            "Use workbook-aware tooling when formulas or formatting matter.",
        ],
        postconditions=[
            "Requested target cells/ranges are updated.",
            "Unrelated sheets, formulas, formats, and merged-cell structure are preserved.",
            "Workbook output remains readable and keeps the requested suffix.",
            "WORKBOOK_SHEETS_MISSING and WORKBOOK_TARGET_SHEET_MISSING are absent.",
            "WORKBOOK_FORMULA_CHANGED is absent when formula_preserve_refs are present.",
        ],
        forbidden_when=[
            "Task is a pure dataframe/CSV transformation with no Excel workbook semantics.",
            "Instruction explicitly asks to discard workbook structure during format conversion.",
        ],
        failure_codes=[
            "OUTPUT_UNREADABLE",
            "OUTPUT_SUFFIX_MISMATCH",
            "MENTIONED_COLUMNS_MISSING",
            "WORKBOOK_SHEETS_MISSING",
            "WORKBOOK_TARGET_SHEET_MISSING",
            "WORKBOOK_FORMULA_CHANGED",
        ],
        plan_step_ids=["inspect_excel_ranges", "write_outputs"],
        contract_refs=["excel_range_constraints", "expected_output", "allowed_mutation"],
    ),
)


def retrieve_error_rules(
    *,
    task_contract: dict[str, Any] | None = None,
    plan_ir: dict[str, Any] | None = None,
    public_failure_codes: Iterable[str] | None = None,
    limit: int = 6,
) -> list[dict[str, Any]]:
    """Return general error rules relevant to public contracts, PlanIR, and failures."""

    contract = task_contract if isinstance(task_contract, dict) else {}
    plan = plan_ir if isinstance(plan_ir, dict) else {}
    failures = {str(code) for code in (public_failure_codes or []) if code}
    plan_step_ids = {
        str(step.get("id"))
        for step in plan.get("steps", []) or []
        if isinstance(step, dict) and step.get("id")
    }

    ranked: list[tuple[int, str, ErrorRule]] = []
    for rule in BUILTIN_ERROR_RULES:
        score = _rule_match_score(rule, contract, plan_step_ids, failures)
        if score > 0:
            ranked.append((score, rule.name, rule))

    ranked.sort(key=lambda item: (-item[0], item[1]))
    return [
        {
            **rule.to_context(),
            "match_score": score,
            "matched_failure_codes": sorted(set(rule.failure_codes) & failures),
        }
        for score, _, rule in ranked[:limit]
    ]


def error_rule_catalog_summary() -> dict[str, Any]:
    rules = [rule.to_context() for rule in BUILTIN_ERROR_RULES]
    failure_codes = sorted(
        {
            str(code)
            for rule in rules
            for code in rule.get("failure_codes", []) or []
        }
    )
    capabilities = sorted({str(rule.get("capability")) for rule in rules if rule.get("capability")})
    return {
        "schema_version": "p4.error_rule_catalog.v1",
        "rule_count": len(rules),
        "capabilities": capabilities,
        "failure_code_count": len(failure_codes),
        "failure_codes": failure_codes,
        "all_public_contract_only": all(
            bool(rule.get("public_contract_only"))
            and rule.get("source") == "p4.builtin_public_error_rule"
            and bool(rule.get("contract_refs"))
            and bool(rule.get("preconditions"))
            and bool(rule.get("postconditions"))
            and "forbidden_when" in rule
            for rule in rules
        ),
        "rules": rules,
    }


def _rule_match_score(
    rule: ErrorRule,
    contract: dict[str, Any],
    plan_step_ids: set[str],
    failures: set[str],
) -> int:
    operation_hints = contract.get("operation_hints", {}) if isinstance(contract, dict) else {}
    schema_constraints = contract.get("schema_constraints", {}) if isinstance(contract, dict) else {}
    expected_output = contract.get("expected_output", {}) if isinstance(contract, dict) else {}
    allowed_mutation = contract.get("allowed_mutation", {}) if isinstance(contract, dict) else {}

    score = 0
    score += 6 * len(set(rule.failure_codes) & failures)
    score += 2 * len(set(rule.plan_step_ids) & plan_step_ids)

    if rule.name == "join_cardinality_bounds" and operation_hints.get("join"):
        score += 4
    elif rule.name == "exact_output_schema_no_helpers":
        if schema_constraints.get("exact_projection_requested"):
            score += 4
        if "write_outputs" in plan_step_ids:
            score += 1
    elif rule.name == "stable_rank_then_limit":
        if operation_hints.get("sort"):
            score += 2
        if operation_hints.get("top_k"):
            score += 2
    elif rule.name == "deduplicate_key_cardinality":
        dedup_constraints = contract.get("dedup_constraints", {}) if isinstance(contract, dict) else {}
        if operation_hints.get("deduplicate"):
            score += 4
        if dedup_constraints.get("dedup_requested"):
            score += 3
    elif rule.name == "groupby_key_cardinality":
        groupby_constraints = contract.get("groupby_constraints", {}) if isinstance(contract, dict) else {}
        if operation_hints.get("groupby"):
            score += 4
        if groupby_constraints.get("groupby_requested"):
            score += 3
    elif rule.name == "artifact_write_safety":
        if expected_output.get("write_under_output_path_dir", False):
            score += 2
        if expected_output.get("filename_hints"):
            score += 2
        if isinstance(expected_output.get("output_file_count_hint"), int):
            score += 2
        if not allowed_mutation.get("may_modify_input_files", False):
            score += 2
    elif rule.name == "excel_range_grounding_before_edit":
        excel_constraints = contract.get("excel_range_constraints", {}) if isinstance(contract, dict) else {}
        if operation_hints.get("excel_range_inspection"):
            score += 4
        if excel_constraints.get("range_inspection_requested"):
            score += 3

    return score
