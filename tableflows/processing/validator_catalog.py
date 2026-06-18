from __future__ import annotations

from copy import deepcopy
from typing import Any


PUBLIC_VALIDATOR_CATALOG: list[dict[str, Any]] = [
    {
        "name": "artifact_file_contract",
        "stage": "P3",
        "source": "p3.public_validator_catalog",
        "public_contract_only": True,
        "contract_refs": ["expected_output", "allowed_mutation"],
        "failure_codes": [
            "NO_OUTPUT_FILES",
            "MISSING_OUTPUT_FILE",
            "OUTPUT_SUFFIX_MISMATCH",
            "OUTPUT_FILENAME_MISMATCH",
            "OUTPUT_FILE_COUNT_MISMATCH",
            "OUTPUT_OUTSIDE_DIR",
            "OUTPUT_UNREADABLE",
            "INPUT_MUTATED",
            "INPUT_MISSING_AFTER_EXECUTION",
        ],
        "preconditions": [
            "The public task contract specifies output file expectations or input immutability.",
            "The produced artifact paths are known after executor completion.",
        ],
        "postconditions": [
            "Outputs exist under the run output directory.",
            "Raw inputs remain unchanged unless public mutation permission is present.",
        ],
        "forbidden_when": [
            "The check would require hidden answers, ground truth files, official benchmark scores, or task-id-specific knowledge.",
        ],
        "generalization_note": "File existence, location, suffix, count, and input immutability are general artifact safety contracts.",
    },
    {
        "name": "schema_projection_contract",
        "stage": "P3",
        "source": "p3.public_validator_catalog",
        "public_contract_only": True,
        "contract_refs": ["schema_constraints"],
        "failure_codes": [
            "MENTIONED_COLUMNS_MISSING",
            "EXACT_SCHEMA_MISMATCH",
            "OUTPUT_HELPER_COLUMNS_PRESENT",
        ],
        "preconditions": [
            "Requested columns are mentioned in the public instruction and resolved against the public workbook profile.",
            "The output table can be read with a public parser such as pandas or openpyxl.",
        ],
        "postconditions": [
            "Mentioned columns exist in the output.",
            "Exact projection tasks have exactly the requested columns in the requested order.",
            "Accidental helper columns such as indexes or merge indicators are removed.",
        ],
        "forbidden_when": [
            "Column order or expected schema is available only from hidden answers or official evaluator internals.",
        ],
        "generalization_note": "Schema projection and helper-column cleanup apply to ordinary table transformation tasks across datasets.",
    },
    {
        "name": "row_transform_contract",
        "stage": "P3",
        "source": "p3.public_validator_catalog",
        "public_contract_only": True,
        "contract_refs": [
            "row_constraints",
            "top_k_constraints",
            "sort_constraints",
            "dedup_constraints",
            "groupby_constraints",
        ],
        "failure_codes": [
            "ROW_COUNT_MISMATCH",
            "TOP_K_ROW_COUNT_EXCEEDED",
            "SORT_ORDER_VIOLATION",
            "DUPLICATE_ROWS_REMAIN",
            "DEDUP_ROW_COUNT_MISMATCH",
            "GROUPBY_KEY_DUPLICATES_REMAIN",
            "GROUPBY_ROW_COUNT_MISMATCH",
        ],
        "preconditions": [
            "The public task contract marks row preservation, top-k, sorting, deduplication, or grouping as requested.",
            "The relevant key or sort columns are present in the output.",
        ],
        "postconditions": [
            "Row count follows the public row operation contract.",
            "Sorting, top-k, deduplication, and grouping invariants hold when the public contract makes them checkable.",
        ],
        "forbidden_when": [
            "The expected values require comparing against hidden answer artifacts instead of public invariants.",
        ],
        "generalization_note": "These checks are meta table-operation invariants, not benchmark-specific answer checks.",
    },
    {
        "name": "join_cardinality_contract",
        "stage": "P3",
        "source": "p3.public_validator_catalog",
        "public_contract_only": True,
        "contract_refs": ["join_constraints", "join_cardinality_constraints"],
        "failure_codes": [
            "JOIN_CARTESIAN_BOUND_EXCEEDED",
            "LEFT_JOIN_ROW_COUNT_TOO_LOW",
            "LEFT_JOIN_UNIQUE_RIGHT_ROW_COUNT_MISMATCH",
            "INNER_JOIN_UNIQUE_KEY_BOUND_EXCEEDED",
        ],
        "preconditions": [
            "The task publicly requests a join and at least two public input tables are profiled.",
            "Input row counts are known from the workbook profile.",
            "Strict row preservation is disabled when the public task also asks for a later row-reducing operation.",
        ],
        "postconditions": [
            "Output row count does not exceed the cartesian product upper bound.",
            "A left join does not drop left rows when no later public row-reduction step is planned.",
            "A left join with a unique right key preserves the left row count.",
            "An inner join with either side key unique does not exceed min(left_rows, right_rows).",
        ],
        "forbidden_when": [
            "Join type, row counts, or key uniqueness cannot be inferred from public task text and public workbook profiling.",
            "The public task permits filtering, top-k, grouping, or deduplication after the join and strict row preservation is therefore unsafe.",
        ],
        "generalization_note": "The cardinality bounds are relational invariants and remain dataset independent.",
    },
    {
        "name": "workbook_structure_contract",
        "stage": "P3",
        "source": "p3.public_validator_catalog",
        "public_contract_only": True,
        "contract_refs": ["excel_range_constraints"],
        "failure_codes": [
            "WORKBOOK_SHEETS_MISSING",
            "WORKBOOK_TARGET_SHEET_MISSING",
            "WORKBOOK_FORMULA_CHANGED",
        ],
        "preconditions": [
            "The public task mentions sheets, cells, ranges, or formula preservation.",
            "The input and output workbooks can be inspected with openpyxl.",
        ],
        "postconditions": [
            "Mentioned sheets exist in the output workbook.",
            "Publicly requested formula-preservation cells remain formulas when compared to the input workbook.",
        ],
        "forbidden_when": [
            "The expected workbook state is known only from hidden answer workbooks or evaluator-only logic.",
        ],
        "generalization_note": "Workbook sheet/range/formula checks are public spreadsheet editing contracts.",
    },
]


def public_validator_catalog() -> list[dict[str, Any]]:
    return deepcopy(PUBLIC_VALIDATOR_CATALOG)


def public_validator_catalog_summary() -> dict[str, Any]:
    checks = public_validator_catalog()
    failure_codes = sorted(
        {
            str(code)
            for check in checks
            for code in check.get("failure_codes", []) or []
        }
    )
    return {
        "schema_version": "p3.public_validator_catalog.v1",
        "validator_count": len(checks),
        "failure_code_count": len(failure_codes),
        "failure_codes": failure_codes,
        "all_public_contract_only": all(bool(check.get("public_contract_only")) for check in checks),
        "checks": checks,
    }
