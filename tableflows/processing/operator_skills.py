from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Iterable


@dataclass(frozen=True)
class OperatorSkill:
    """Auditable, benchmark-agnostic table operation guidance."""

    name: str
    capability: str
    description: str
    applies_when: list[str]
    preconditions: list[str]
    postconditions: list[str]
    forbidden_when: list[str]
    failure_codes: list[str] = field(default_factory=list)
    operator_hints: list[str] = field(default_factory=list)
    plan_step_ids: list[str] = field(default_factory=list)
    template: str = ""
    source: str = "p4.builtin_general_table_skill"

    def to_context(self) -> dict[str, Any]:
        return asdict(self)


BUILTIN_OPERATOR_SKILLS: tuple[OperatorSkill, ...] = (
    OperatorSkill(
        name="left_preserve_join",
        capability="join",
        description="Implement a left join while preserving every row from the left table when no later row-reducing operation is requested.",
        applies_when=[
            "task_contract.operation_hints.join is true",
            "task_contract.join_constraints.join_type_hint is left",
            "task_contract.join_cardinality_constraints.strict_join_row_preservation_allowed is true",
        ],
        preconditions=[
            "Identify the left input table from input order or explicit instruction.",
            "Resolve join keys from contract hints or inspect matching columns.",
            "Check whether later filter/top_k/groupby/deduplicate steps are planned.",
        ],
        postconditions=[
            "Output row count is at least the left table row count.",
            "If the right key is unique, output row count equals the left table row count.",
            "Unmatched right-side fields remain null or blank rather than dropping left rows.",
        ],
        forbidden_when=[
            "A later public PlanIR step intentionally reduces rows.",
            "The instruction explicitly asks for matching rows only or an inner join.",
        ],
        failure_codes=[
            "LEFT_JOIN_ROW_COUNT_TOO_LOW",
            "LEFT_JOIN_UNIQUE_RIGHT_ROW_COUNT_MISMATCH",
        ],
        operator_hints=["join"],
        plan_step_ids=["apply_join"],
        template=(
            "Use pandas.merge(left_df, right_df, how='left', on=keys). "
            "Keep the merged frame as the base for subsequent non-row-dropping edits."
        ),
    ),
    OperatorSkill(
        name="inner_unique_key_bound",
        capability="join",
        description="Use unique-key cardinality to avoid accidental many-to-many expansion in inner joins.",
        applies_when=[
            "task_contract.operation_hints.join is true",
            "task_contract.join_constraints.join_type_hint is inner",
            "one side of the join key is unique",
        ],
        preconditions=[
            "Inspect duplicate counts on candidate join keys before merging.",
            "Confirm whether duplicate expansion is intended by the instruction.",
        ],
        postconditions=[
            "If either side key is unique, row count does not exceed min(left_rows, right_rows).",
            "Unexpected duplicate joins are resolved by choosing the intended key or deduplicating only when instructed.",
        ],
        forbidden_when=[
            "The instruction explicitly asks to explode combinations or preserve many-to-many matches.",
        ],
        failure_codes=["INNER_JOIN_UNIQUE_KEY_BOUND_EXCEEDED"],
        operator_hints=["join"],
        plan_step_ids=["apply_join"],
        template=(
            "Before merge, compare df[key].duplicated().any() on each side. "
            "After merge, assert len(out) <= min(len(left), len(right)) when a side is unique."
        ),
    ),
    OperatorSkill(
        name="exact_schema_projection",
        capability="schema",
        description="Project exactly the requested columns and preserve requested order.",
        applies_when=[
            "task_contract.schema_constraints.exact_projection_requested is true",
            "task_contract.schema_constraints.exact_projection_columns is non-empty",
        ],
        preconditions=[
            "Map requested column names to real columns using workbook profile.",
            "Create missing requested columns only when the instruction asks for derived/default columns.",
        ],
        postconditions=[
            "Output columns equal exact_projection_columns in order.",
            "No helper, index, merge suffix, or scratch columns remain in final output.",
        ],
        forbidden_when=[
            "The instruction says to preserve all original columns.",
        ],
        failure_codes=["EXACT_SCHEMA_MISMATCH", "MENTIONED_COLUMNS_MISSING"],
        operator_hints=["projection"],
        plan_step_ids=["write_outputs"],
        template="Finalize with output_df = output_df[exact_columns].copy() after all derived columns are created.",
    ),
    OperatorSkill(
        name="drop_helper_columns",
        capability="schema",
        description="Remove accidental helper/index columns before writing the final table.",
        applies_when=[
            "public validator reports OUTPUT_HELPER_COLUMNS_PRESENT",
            "generated output contains pandas index, merge indicator, or scratch helper columns",
        ],
        preconditions=[
            "Inspect output columns after all joins/sorts/projections.",
            "Separate requested real columns from accidental helper columns.",
        ],
        postconditions=[
            "Columns such as Unnamed: 0, _merge, and __index_level_0__ are absent from final output.",
            "Requested data columns and column order remain unchanged.",
        ],
        forbidden_when=[
            "The user explicitly requested a column with one of those exact helper names.",
        ],
        failure_codes=["OUTPUT_HELPER_COLUMNS_PRESENT", "EXACT_SCHEMA_MISMATCH"],
        operator_hints=["projection", "write"],
        plan_step_ids=["write_outputs"],
        template=(
            "Before writing, drop accidental helper columns with: "
            "df = df[[c for c in df.columns if c not in {'_merge', '__index_level_0__'} "
            "and not str(c).startswith('Unnamed: ')]].copy(); write with index=False."
        ),
    ),
    OperatorSkill(
        name="stable_sort_top_k",
        capability="ranking",
        description="Apply stable sort before top-k selection so ranking tasks are deterministic.",
        applies_when=[
            "task_contract.operation_hints.sort is true",
            "task_contract.operation_hints.top_k is true",
        ],
        preconditions=[
            "Resolve sort columns and direction from contract or inspect candidate numeric/date columns.",
            "Keep original order as the final tie-breaker unless the instruction states another tie-breaker.",
        ],
        postconditions=[
            "Output is sorted in requested direction before truncation.",
            "Output row count is less than or equal to k.",
        ],
        forbidden_when=[
            "The instruction asks to sample arbitrary rows rather than top or first rows.",
        ],
        failure_codes=["SORT_ORDER_VIOLATION", "TOP_K_ROW_COUNT_EXCEEDED"],
        operator_hints=["sort", "top_k"],
        plan_step_ids=["apply_sort", "apply_top_k"],
        template=(
            "Use sort_values(..., kind='stable') and then head(k) or tail(k) according to the requested mode."
        ),
    ),
    OperatorSkill(
        name="groupby_named_aggregation",
        capability="aggregation",
        description="Use named aggregation to avoid ambiguous MultiIndex columns and accidental column loss.",
        applies_when=[
            "task_contract.operation_hints.groupby is true",
        ],
        preconditions=[
            "Identify group keys, value columns, and aggregation functions separately.",
            "Decide output column names before running the aggregation.",
        ],
        postconditions=[
            "Output has flat columns with explicit names.",
            "Row count equals the number of groups unless a later operation changes it.",
            "Group keys are unique in the aggregated output.",
        ],
        forbidden_when=[
            "The task asks for row-level transforms rather than grouped summaries.",
        ],
        failure_codes=[
            "EXACT_SCHEMA_MISMATCH",
            "ROW_COUNT_MISMATCH",
            "GROUPBY_KEY_DUPLICATES_REMAIN",
            "GROUPBY_ROW_COUNT_MISMATCH",
        ],
        operator_hints=["groupby"],
        plan_step_ids=["apply_groupby"],
        template=(
            "Use df.groupby(keys, dropna=False).agg(new_col=(value_col, func)).reset_index() "
            "instead of relying on unnamed aggregate columns."
        ),
    ),
    OperatorSkill(
        name="deduplicate_by_key",
        capability="deduplication",
        description="Remove duplicate rows by the public key columns while preserving deterministic row retention.",
        applies_when=[
            "task_contract.operation_hints.deduplicate is true",
            "task_contract.dedup_constraints.dedup_requested is true",
            "dedup key hints are available from the public task contract",
        ],
        preconditions=[
            "Resolve deduplication keys from task_contract.dedup_constraints.dedup_key_hints.",
            "Choose the row retention rule from the instruction; default to first occurrence with stable input order.",
            "Check whether a later sort/top_k/groupby step intentionally changes row count.",
        ],
        postconditions=[
            "DUPLICATE_ROWS_REMAIN is absent for the dedup key columns.",
            "When key_unique_count_hint is available, output row count equals that public profile count.",
            "Columns unrelated to deduplication remain available for later steps.",
        ],
        forbidden_when=[
            "The instruction asks to mark duplicates rather than remove rows.",
            "The instruction asks to keep all duplicate records for auditing.",
        ],
        failure_codes=["DUPLICATE_ROWS_REMAIN", "DEDUP_ROW_COUNT_MISMATCH"],
        operator_hints=["deduplicate"],
        plan_step_ids=["deduplicate_rows"],
        template=(
            "Use df.drop_duplicates(subset=dedup_keys, keep='first') after preserving the intended input order. "
            "If a public key_unique_count_hint exists, assert len(out) == key_unique_count_hint."
        ),
    ),
    OperatorSkill(
        name="input_immutability",
        capability="artifact_safety",
        description="Treat raw input files as read-only and write all outputs under the run output directory.",
        applies_when=[
            "task_contract.allowed_mutation.may_modify_input_files is false",
            "task_contract.expected_output.write_under_output_path_dir is true",
        ],
        preconditions=[
            "Open raw files only for reading.",
            "Construct output paths from output_dir/res_path, not from raw input directories.",
        ],
        postconditions=[
            "Input hashes remain unchanged after execution.",
            "All submitted output files are inside the output directory.",
            "Explicitly requested output filenames and output file counts are respected.",
        ],
        forbidden_when=[],
        failure_codes=[
            "INPUT_MUTATED",
            "OUTPUT_OUTSIDE_DIR",
            "OUTPUT_FILENAME_MISMATCH",
            "OUTPUT_FILE_COUNT_MISMATCH",
        ],
        operator_hints=["write"],
        plan_step_ids=["write_outputs"],
        template=(
            "Never call to_csv/to_excel on an input path; write to Path(output_dir) / desired_filename. "
            "When expected_output.filename_hints is present, use that basename exactly."
        ),
    ),
    OperatorSkill(
        name="excel_range_inspection",
        capability="excel_workbook_grounding",
        description="Inspect workbook sheets, target ranges, formulas, and visible values before editing Excel artifacts.",
        applies_when=[
            "task_contract.operation_hints.excel_range_inspection is true",
            "task_contract.excel_range_constraints.range_inspection_requested is true",
            "PlanIR contains inspect_excel_ranges",
        ],
        preconditions=[
            "List workbook sheet names and identify the sheet named by the instruction or nearest target area.",
            "Read target cell/range values and formulas before writing.",
            "For format-sensitive tasks, inspect existing number formats, fills, fonts, and merged cells around the target range.",
        ],
        postconditions=[
            "Only the requested cells/ranges are changed unless the instruction asks for broader edits.",
            "Unrelated sheets, formulas, and formatting are preserved.",
            "Workbook output remains readable by openpyxl/pandas and uses the requested suffix.",
        ],
        forbidden_when=[
            "The input is not an Excel workbook and no workbook output is requested.",
            "The instruction asks only for pure CSV/table transformation with no sheet/cell/range semantics.",
        ],
        failure_codes=[
            "OUTPUT_UNREADABLE",
            "OUTPUT_SUFFIX_MISMATCH",
            "MENTIONED_COLUMNS_MISSING",
            "WORKBOOK_SHEETS_MISSING",
            "WORKBOOK_TARGET_SHEET_MISSING",
            "WORKBOOK_FORMULA_CHANGED",
        ],
        operator_hints=["excel_range_inspection"],
        plan_step_ids=["inspect_excel_ranges", "write_outputs"],
        template=(
            "Use openpyxl.load_workbook(input_path, data_only=False) to inspect sheet names, formulas, "
            "and target ranges; save a copied workbook under output_dir after applying the requested edit."
        ),
    ),
)


def retrieve_operator_skills(
    *,
    task_contract: dict[str, Any] | None = None,
    plan_ir: dict[str, Any] | None = None,
    public_failure_codes: Iterable[str] | None = None,
    limit: int = 6,
) -> list[dict[str, Any]]:
    """Return general skills relevant to the public contract and failures."""

    contract = task_contract if isinstance(task_contract, dict) else {}
    plan = plan_ir if isinstance(plan_ir, dict) else {}
    failures = {str(code) for code in (public_failure_codes or []) if code}
    plan_step_ids = {
        str(step.get("id"))
        for step in plan.get("steps", []) or []
        if isinstance(step, dict) and step.get("id")
    }

    ranked: list[tuple[int, str, OperatorSkill]] = []
    for skill in BUILTIN_OPERATOR_SKILLS:
        score = _skill_match_score(skill, contract, plan_step_ids, failures)
        if score > 0:
            ranked.append((score, skill.name, skill))

    ranked.sort(key=lambda item: (-item[0], item[1]))
    return [
        {
            **skill.to_context(),
            "match_score": score,
            "matched_failure_codes": sorted(set(skill.failure_codes) & failures),
        }
        for score, _, skill in ranked[:limit]
    ]


def operator_skill_catalog_summary() -> dict[str, Any]:
    skills = [skill.to_context() for skill in BUILTIN_OPERATOR_SKILLS]
    failure_codes = sorted(
        {
            str(code)
            for skill in skills
            for code in skill.get("failure_codes", []) or []
        }
    )
    capabilities = sorted({str(skill.get("capability")) for skill in skills if skill.get("capability")})
    return {
        "schema_version": "p4.operator_skill_catalog.v1",
        "skill_count": len(skills),
        "capabilities": capabilities,
        "failure_code_count": len(failure_codes),
        "failure_codes": failure_codes,
        "all_public_contract_only": all(
            skill.get("source") == "p4.builtin_general_table_skill"
            and bool(skill.get("preconditions"))
            and bool(skill.get("postconditions"))
            and "forbidden_when" in skill
            for skill in skills
        ),
        "skills": skills,
    }


def _skill_match_score(
    skill: OperatorSkill,
    contract: dict[str, Any],
    plan_step_ids: set[str],
    failures: set[str],
) -> int:
    operation_hints = contract.get("operation_hints", {}) if isinstance(contract, dict) else {}
    join_constraints = contract.get("join_constraints", {}) if isinstance(contract, dict) else {}
    schema_constraints = contract.get("schema_constraints", {}) if isinstance(contract, dict) else {}
    top_k_constraints = contract.get("top_k_constraints", {}) if isinstance(contract, dict) else {}
    sort_constraints = contract.get("sort_constraints", {}) if isinstance(contract, dict) else {}
    allowed_mutation = contract.get("allowed_mutation", {}) if isinstance(contract, dict) else {}
    expected_output = contract.get("expected_output", {}) if isinstance(contract, dict) else {}

    score = 0
    score += 5 * len(set(skill.failure_codes) & failures)
    score += 2 * len(set(skill.plan_step_ids) & plan_step_ids)

    if skill.name == "left_preserve_join":
        if not _join_preservation_allowed(contract):
            return 0
        if operation_hints.get("join") and join_constraints.get("join_type_hint") == "left":
            score += 4
        score += 2
    elif skill.name == "inner_unique_key_bound":
        if operation_hints.get("join") and join_constraints.get("join_type_hint") == "inner":
            score += 4
    elif skill.name == "exact_schema_projection":
        if schema_constraints.get("exact_projection_requested"):
            score += 5
    elif skill.name == "drop_helper_columns":
        if "OUTPUT_HELPER_COLUMNS_PRESENT" in failures:
            score += 5
        if schema_constraints.get("exact_projection_requested"):
            score += 1
    elif skill.name == "stable_sort_top_k":
        if sort_constraints.get("sort_requested") or operation_hints.get("sort"):
            score += 2
        if top_k_constraints.get("top_k_requested") or operation_hints.get("top_k"):
            score += 2
    elif skill.name == "groupby_named_aggregation":
        groupby_constraints = contract.get("groupby_constraints", {}) if isinstance(contract, dict) else {}
        if operation_hints.get("groupby"):
            score += 5
        if groupby_constraints.get("groupby_requested"):
            score += 3
    elif skill.name == "deduplicate_by_key":
        dedup_constraints = contract.get("dedup_constraints", {}) if isinstance(contract, dict) else {}
        if operation_hints.get("deduplicate"):
            score += 4
        if dedup_constraints.get("dedup_requested"):
            score += 3
    elif skill.name == "input_immutability":
        if not allowed_mutation.get("may_modify_input_files", False):
            score += 2
        if expected_output.get("write_under_output_path_dir", False):
            score += 2
    elif skill.name == "excel_range_inspection":
        excel_constraints = contract.get("excel_range_constraints", {}) if isinstance(contract, dict) else {}
        if operation_hints.get("excel_range_inspection"):
            score += 4
        if excel_constraints.get("range_inspection_requested"):
            score += 3

    return score


def _join_preservation_allowed(contract: dict[str, Any]) -> bool:
    join_cardinality = contract.get("join_cardinality_constraints", {})
    return bool(join_cardinality.get("strict_join_row_preservation_allowed", False))
