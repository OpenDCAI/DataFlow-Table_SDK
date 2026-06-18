from __future__ import annotations

from typing import Any


STEP_CONTRACTS: dict[str, dict[str, Any]] = {
    "inspect_inputs": {
        "preconditions": [
            "Raw input artifacts are available in the SDK workspace.",
            "WorkbookProfile and TaskContract are available to the planner.",
            "No hidden answer, ground truth, or official evaluator artifact is exposed.",
        ],
        "postconditions": [
            "Grounded context identifies input tables, relevant columns, and output contract.",
            "Planned transformations reference public contract fields only.",
        ],
        "failure_refs": [
            "MENTIONED_COLUMNS_MISSING",
            "FORBIDDEN_ARTIFACT_USED",
        ],
    },
    "apply_join": {
        "preconditions": [
            "Join type and candidate join keys are resolved from the task contract or workbook inspection.",
            "Input row counts and key uniqueness hints are known when profile data allows them.",
        ],
        "postconditions": [
            "Output row count does not exceed the cartesian product upper bound.",
            "Left joins preserve left rows when no later row-reducing step is requested.",
            "Left join with unique right key preserves exactly the left row count.",
            "Inner join with a unique key on either side does not exceed min(left_rows, right_rows).",
        ],
        "failure_refs": [
            "JOIN_CARTESIAN_BOUND_EXCEEDED",
            "LEFT_JOIN_ROW_COUNT_TOO_LOW",
            "LEFT_JOIN_UNIQUE_RIGHT_ROW_COUNT_MISMATCH",
            "INNER_JOIN_UNIQUE_KEY_BOUND_EXCEEDED",
        ],
    },
    "apply_filter": {
        "preconditions": [
            "Filter columns and predicates are resolved from public task text and workbook inspection.",
        ],
        "postconditions": [
            "Rows are removed only according to the requested predicate.",
            "Columns unrelated to the filter remain available for later steps.",
        ],
        "failure_refs": [
            "ROW_COUNT_MISMATCH",
            "MENTIONED_COLUMNS_MISSING",
        ],
    },
    "apply_groupby": {
        "preconditions": [
            "Group keys, value columns, aggregation functions, and output names are resolved.",
        ],
        "postconditions": [
            "Grouped output has flat, explicit column names.",
            "Grouped row count equals the number of groups unless a later step reduces rows.",
        ],
        "failure_refs": [
            "EXACT_SCHEMA_MISMATCH",
            "ROW_COUNT_MISMATCH",
            "GROUPBY_KEY_DUPLICATES_REMAIN",
            "GROUPBY_ROW_COUNT_MISMATCH",
        ],
    },
    "deduplicate_rows": {
        "preconditions": [
            "Deduplication keys and row retention rule are explicit in the task contract or instruction.",
        ],
        "postconditions": [
            "Only duplicate rows matching the requested key/rule are removed.",
        ],
        "failure_refs": [
            "ROW_COUNT_MISMATCH",
            "DUPLICATE_ROWS_REMAIN",
            "DEDUP_ROW_COUNT_MISMATCH",
        ],
    },
    "apply_format_conversion": {
        "preconditions": [
            "Input artifact format and requested output suffix are resolved from public task contract.",
            "Workbook sheets, formulas, and visible tabular content are inspected before conversion when applicable.",
        ],
        "postconditions": [
            "Output artifact uses the requested public suffix or format.",
            "Converted content preserves relevant sheets, columns, rows, and visible values unless the task asks otherwise.",
        ],
        "failure_refs": [
            "OUTPUT_SUFFIX_MISMATCH",
            "OUTPUT_UNREADABLE",
            "MENTIONED_COLUMNS_MISSING",
        ],
    },
    "inspect_excel_ranges": {
        "preconditions": [
            "WorkbookProfile exposes sheet names, used ranges, and sheet-level columns when available.",
            "TaskContract includes public sheet, cell, range, formula, or format hints.",
        ],
        "postconditions": [
            "Executor inspects relevant sheets and target ranges before modifying workbook cells.",
            "Formula and format-sensitive tasks preserve unaffected cells and sheets.",
            "Range edits stay within the public allowed mutation contract.",
        ],
        "failure_refs": [
            "MENTIONED_COLUMNS_MISSING",
            "OUTPUT_UNREADABLE",
            "OUTPUT_SUFFIX_MISMATCH",
        ],
    },
    "apply_sort": {
        "preconditions": [
            "Sort columns and direction are resolved from the task contract.",
        ],
        "postconditions": [
            "Output is sorted with a stable ordering in the requested direction.",
        ],
        "failure_refs": [
            "SORT_ORDER_VIOLATION",
        ],
    },
    "apply_top_k": {
        "preconditions": [
            "Top-k value is resolved from the task contract.",
            "Required ranking or ordering steps are applied before truncation when requested.",
        ],
        "postconditions": [
            "Output row count is less than or equal to k.",
        ],
        "failure_refs": [
            "TOP_K_ROW_COUNT_EXCEEDED",
        ],
    },
    "apply_general_table_transformation": {
        "preconditions": [
            "No specific operation hint is confidently extracted from the public task contract.",
            "Executor must inspect the workbook before writing code.",
        ],
        "postconditions": [
            "The produced artifact satisfies expected output, schema, row, and mutation contracts.",
        ],
        "failure_refs": [
            "NO_OUTPUT_FILES",
            "MISSING_OUTPUT_FILE",
            "OUTPUT_UNREADABLE",
        ],
    },
    "write_outputs": {
        "preconditions": [
            "Final dataframe or workbook state is ready for serialization.",
            "Output path is constructed under the run output directory.",
            "Raw input files are treated as read-only unless public contract explicitly allows mutation.",
        ],
        "postconditions": [
            "At least one output artifact exists under the output directory.",
            "Output suffix matches the expected output contract when specified.",
            "No pandas index, merge indicator, scratch helper, or accidental helper column remains.",
            "Input artifact hashes remain unchanged when mutation is disallowed.",
        ],
        "failure_refs": [
            "NO_OUTPUT_FILES",
            "MISSING_OUTPUT_FILE",
            "OUTPUT_SUFFIX_MISMATCH",
            "OUTPUT_OUTSIDE_DIR",
            "OUTPUT_HELPER_COLUMNS_PRESENT",
            "INPUT_MUTATED",
        ],
    },
    "public_verify": {
        "preconditions": [
            "Output artifacts are written and readable by public validator tools.",
            "Validator inputs include only public contract, artifact paths, and raw-input hashes.",
        ],
        "postconditions": [
            "Validator emits answer-free pass/fail status and public failure codes.",
            "Official benchmark evaluator scores are not visible to the Agent or repair loop.",
        ],
        "failure_refs": [
            "OUTPUT_UNREADABLE",
            "EXACT_SCHEMA_MISMATCH",
            "SORT_ORDER_VIOLATION",
            "TOP_K_ROW_COUNT_EXCEEDED",
        ],
    },
    "bounded_repair": {
        "preconditions": [
            "Repair is triggered only by public validation failure codes or runtime errors.",
            "Official benchmark score, hidden answer, and evaluator diffs are unavailable.",
        ],
        "postconditions": [
            "Repair changes are bounded to the failed public contract or runtime error.",
            "Repaired output is re-run through public verification before reporting.",
        ],
        "failure_refs": [
            "OFFICIAL_SCORE_DRIVEN_REPAIR",
            "OFFICIAL_SCORE_VISIBLE",
            "TASK_SPECIFIC_PATCH_USED",
        ],
        "forbidden_inputs": [
            "official_benchmark_score",
            "hidden_answer",
            "ground_truth",
            "evaluator_diff",
            "task_id_specific_patch",
        ],
    },
}


def build_plan_ir(task_contract: dict[str, Any]) -> dict[str, Any]:
    operation_hints = task_contract.get("operation_hints", {}) if isinstance(task_contract, dict) else {}
    steps: list[dict[str, Any]] = [
        _with_contract(
            {
                "id": "inspect_inputs",
                "kind": "inspect",
                "inputs": ["workbook_profile", "task_contract"],
                "outputs": ["grounded_context"],
            }
        )
    ]

    if operation_hints.get("join"):
        steps.append(
            _with_contract(
                {
                    "id": "apply_join",
                    "kind": "transform",
                    "operator_hint": "join",
                    "contract_ref": "join_constraints",
                }
            )
        )
    if operation_hints.get("filter"):
        steps.append(
            _with_contract(
                {
                    "id": "apply_filter",
                    "kind": "transform",
                    "operator_hint": "filter",
                }
            )
        )
    if operation_hints.get("groupby"):
        steps.append(
            _with_contract(
                {
                    "id": "apply_groupby",
                    "kind": "transform",
                    "operator_hint": "groupby_aggregation",
                }
            )
        )
    if operation_hints.get("deduplicate"):
        steps.append(
            _with_contract(
                {
                    "id": "deduplicate_rows",
                    "kind": "transform",
                    "operator_hint": "deduplicate",
                }
            )
        )
    if operation_hints.get("format_conversion"):
        steps.append(
            _with_contract(
                {
                    "id": "apply_format_conversion",
                    "kind": "transform",
                    "operator_hint": "format_conversion",
                    "contract_ref": "expected_output",
                }
            )
        )
    if operation_hints.get("excel_range_inspection"):
        steps.append(
            _with_contract(
                {
                    "id": "inspect_excel_ranges",
                    "kind": "inspect",
                    "operator_hint": "excel_range_inspection",
                    "contract_ref": "excel_range_constraints",
                }
            )
        )
    if operation_hints.get("sort"):
        steps.append(
            _with_contract(
                {
                    "id": "apply_sort",
                    "kind": "transform",
                    "operator_hint": "sort",
                    "contract_ref": "sort_constraints",
                }
            )
        )
    if operation_hints.get("top_k"):
        steps.append(
            _with_contract(
                {
                    "id": "apply_top_k",
                    "kind": "transform",
                    "operator_hint": "top_k",
                    "contract_ref": "top_k_constraints",
                }
            )
        )
    if not any(operation_hints.values()):
        steps.append(
            _with_contract(
                {
                    "id": "apply_general_table_transformation",
                    "kind": "transform",
                    "operator_hint": "general_pandas_or_openpyxl",
                }
            )
        )

    steps.extend(
        [
            _with_contract(
                {
                    "id": "write_outputs",
                    "kind": "write",
                    "contract_ref": "expected_output",
                }
            ),
            _with_contract(
                {
                    "id": "public_verify",
                    "kind": "verify",
                    "validator": "output_artifact_contract",
                }
            ),
            _with_contract(
                {
                    "id": "bounded_repair",
                    "kind": "repair",
                    "condition": "public_verify emits failure_codes",
                    "allowed_inputs": ["public_validation_failure_codes", "runtime_errors"],
                }
            ),
        ]
    )
    return {
        "schema_version": "p2.plan_ir.v1",
        "planner": "deterministic_contract_planner",
        "steps": steps,
    }


def _with_contract(step: dict[str, Any]) -> dict[str, Any]:
    metadata = STEP_CONTRACTS.get(str(step.get("id")), {})
    return {
        **step,
        "audit": {
            "contract_basis": "public_task_contract_and_workbook_profile",
            "preconditions": list(metadata.get("preconditions", [])),
            "postconditions": list(metadata.get("postconditions", [])),
            "failure_refs": list(metadata.get("failure_refs", [])),
            "forbidden_inputs": list(metadata.get("forbidden_inputs", [])),
        },
    }
