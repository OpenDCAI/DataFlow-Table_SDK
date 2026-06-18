from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Iterable

import pandas as pd
from openpyxl import load_workbook

from tableflows.processing.validator_catalog import public_validator_catalog_summary


def validate_processing_outputs(
    *,
    processed_files: Iterable[str | Path],
    output_dir: str | Path,
    task_contract: dict[str, Any] | None = None,
    input_files: Iterable[str | Path] | None = None,
    input_hashes_before: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Run public, answer-free checks for generated table artifacts."""

    output_root = Path(output_dir).resolve()
    files = [Path(item) for item in processed_files]
    checks: list[dict[str, Any]] = []
    errors: list[str] = []
    failure_codes: list[dict[str, Any]] = []
    warnings: list[str] = []
    contract = task_contract if isinstance(task_contract, dict) else {}
    expected_output = contract.get("expected_output", {}) if isinstance(contract, dict) else {}
    schema_constraints = contract.get("schema_constraints", {}) if isinstance(contract, dict) else {}
    row_constraints = contract.get("row_constraints", {}) if isinstance(contract, dict) else {}
    sort_constraints = contract.get("sort_constraints", {}) if isinstance(contract, dict) else {}
    top_k_constraints = contract.get("top_k_constraints", {}) if isinstance(contract, dict) else {}
    dedup_constraints = contract.get("dedup_constraints", {}) if isinstance(contract, dict) else {}
    groupby_constraints = contract.get("groupby_constraints", {}) if isinstance(contract, dict) else {}
    join_constraints = contract.get("join_constraints", {}) if isinstance(contract, dict) else {}
    join_cardinality = contract.get("join_cardinality_constraints", {}) if isinstance(contract, dict) else {}
    excel_range = contract.get("excel_range_constraints", {}) if isinstance(contract, dict) else {}
    allowed_mutation = contract.get("allowed_mutation", {}) if isinstance(contract, dict) else {}
    suffix_hint = str(expected_output.get("suffix_hint", "") or "").lower()
    filename_hints = [
        str(name)
        for name in expected_output.get("filename_hints", []) or []
        if str(name).strip()
    ]
    output_file_count_hint = expected_output.get("output_file_count_hint")
    mutation_checks = _validate_input_mutation(
        input_files=input_files or [],
        input_hashes_before=input_hashes_before or {},
        allowed_mutation=allowed_mutation,
        errors=errors,
        failure_codes=failure_codes,
    )

    if not files:
        _add_failure(
            errors,
            failure_codes,
            code="NO_OUTPUT_FILES",
            message="no output files were produced",
        )
    _validate_output_file_set(
        files=files,
        filename_hints=filename_hints,
        output_file_count_hint=output_file_count_hint,
        errors=errors,
        failure_codes=failure_codes,
    )

    for file_path in files:
        record: dict[str, Any] = {
            "path": str(file_path),
            "exists": file_path.is_file(),
        }
        try:
            resolved = file_path.resolve()
            record["inside_output_dir"] = resolved.is_relative_to(output_root)
        except Exception:
            record["inside_output_dir"] = False

        suffix = file_path.suffix.lower()
        record["suffix"] = suffix
        if suffix_hint and suffix != suffix_hint:
            _add_failure(
                errors,
                failure_codes,
                code="OUTPUT_SUFFIX_MISMATCH",
                message=f"output suffix {suffix} does not match contract suffix_hint {suffix_hint}",
                actual=suffix,
                expected=suffix_hint,
                path=str(file_path),
            )
        if not record["exists"]:
            _add_failure(
                errors,
                failure_codes,
                code="MISSING_OUTPUT_FILE",
                message=f"missing output file: {file_path}",
                path=str(file_path),
            )
        if not record["inside_output_dir"]:
            _add_failure(
                errors,
                failure_codes,
                code="OUTPUT_OUTSIDE_DIR",
                message=f"output file is outside output directory: {file_path}",
                path=str(file_path),
                expected=str(output_root),
            )

        if record["exists"] and suffix in {".csv", ".tsv"}:
            try:
                sep = "\t" if suffix == ".tsv" else ","
                preview = pd.read_csv(file_path, sep=sep, nrows=5)
                full_df = pd.read_csv(file_path, sep=sep)
                record["readable"] = True
                record["columns"] = [str(column) for column in preview.columns]
                record["preview_rows"] = int(len(preview))
                record["row_count"] = int(len(full_df))
                _validate_dataframe_contract(
                    df=full_df,
                    df_columns=[str(column) for column in full_df.columns],
                    row_count=int(len(full_df)),
                    schema_constraints=schema_constraints,
                    row_constraints=row_constraints,
                    sort_constraints=sort_constraints,
                    top_k_constraints=top_k_constraints,
                    dedup_constraints=dedup_constraints,
                    groupby_constraints=groupby_constraints,
                    join_constraints=join_constraints,
                    join_cardinality=join_cardinality,
                    errors=errors,
                    failure_codes=failure_codes,
                    warnings=warnings,
                )
            except Exception as exc:
                record["readable"] = False
                _add_failure(
                    errors,
                    failure_codes,
                    code="OUTPUT_UNREADABLE",
                    message=f"cannot read tabular output {file_path}: {exc}",
                    path=str(file_path),
                )
        elif record["exists"] and suffix in {".xlsx", ".xlsm", ".xls"}:
            try:
                excel = pd.ExcelFile(file_path)
                record["readable"] = True
                record["sheets"] = list(excel.sheet_names)
                _validate_workbook_contract(
                    sheet_names=list(excel.sheet_names),
                    excel_range_constraints=excel_range,
                    input_files=list(input_files or []),
                    output_file=file_path,
                    errors=errors,
                    failure_codes=failure_codes,
                    warnings=warnings,
                )
                if excel.sheet_names:
                    preview_df = pd.read_excel(file_path, sheet_name=excel.sheet_names[0])
                    record["first_sheet_columns"] = [str(column) for column in preview_df.columns]
                    record["first_sheet_row_count"] = int(len(preview_df))
                    if _should_validate_workbook_first_sheet_dataframe(schema_constraints):
                        _validate_dataframe_contract(
                            df=preview_df,
                            df_columns=[str(column) for column in preview_df.columns],
                            row_count=int(len(preview_df)),
                            schema_constraints=schema_constraints,
                            row_constraints=row_constraints,
                            sort_constraints=sort_constraints,
                            top_k_constraints=top_k_constraints,
                            dedup_constraints=dedup_constraints,
                            groupby_constraints=groupby_constraints,
                            join_constraints=join_constraints,
                            join_cardinality=join_cardinality,
                            errors=errors,
                            failure_codes=failure_codes,
                            warnings=warnings,
                        )
            except Exception as exc:
                record["readable"] = False
                _add_failure(
                    errors,
                    failure_codes,
                    code="OUTPUT_UNREADABLE",
                    message=f"cannot read workbook output {file_path}: {exc}",
                    path=str(file_path),
                )
        elif record["exists"]:
            record["readable"] = True

        checks.append(record)

    valid = not errors
    return {
        "source": "public_validator",
        "validator": "output_artifact_contract",
        "validator_catalog": public_validator_catalog_summary(),
        "contract_checks": {
            "suffix_hint": bool(suffix_hint),
            "filename_hints": bool(filename_hints),
            "output_file_count": isinstance(output_file_count_hint, int),
            "mentioned_columns": bool(schema_constraints.get("mentioned_columns_must_exist")),
            "exact_schema": bool(schema_constraints.get("exact_projection_requested")),
            "row_count": bool(row_constraints.get("preserve_primary_input_row_count_hint")),
            "sort_order": bool(sort_constraints.get("sort_requested")),
            "top_k": bool(top_k_constraints.get("top_k_requested")),
            "deduplication": bool(dedup_constraints.get("dedup_requested")),
            "groupby": bool(groupby_constraints.get("groupby_requested")),
            "join_cardinality": bool(join_cardinality.get("join_cardinality_checkable")),
            "workbook_structure": bool(excel_range.get("range_inspection_requested")),
            "workbook_formula_preservation": bool(excel_range.get("formula_preserve_refs")),
            "input_mutation": bool(mutation_checks),
        },
        "status": "success" if valid else "error",
        "valid": valid,
        "score": 1.0 if valid else 0.0,
        "reason": "public output checks passed" if valid else "; ".join(errors),
        "failure_codes": failure_codes,
        "warnings": warnings,
        "mutation_checks": mutation_checks,
        "checks": checks,
    }


def _add_failure(
    errors: list[str],
    failure_codes: list[dict[str, Any]],
    *,
    code: str,
    message: str,
    severity: str = "error",
    **details: Any,
) -> None:
    errors.append(message)
    failure = {
        "code": code,
        "severity": severity,
        "message": message,
    }
    for key, value in details.items():
        if value is not None:
            failure[key] = value
    failure_codes.append(failure)


def file_sha256(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _should_validate_workbook_first_sheet_dataframe(schema_constraints: dict[str, Any]) -> bool:
    """Opt in to CSV-style checks on workbook first sheets only when explicit.

    Spreadsheet tasks usually edit a target range inside a workbook. The first
    sheet can contain templates, context blocks, blank rows, or helper-looking
    headers that are not the output table. Applying generic CSV validators there
    creates false public failures and can push the SDK agent into bad repairs.
    """
    return bool(schema_constraints.get("apply_to_workbook_first_sheet", False))


def _validate_output_file_set(
    *,
    files: list[Path],
    filename_hints: list[str],
    output_file_count_hint: Any,
    errors: list[str],
    failure_codes: list[dict[str, Any]],
) -> None:
    if isinstance(output_file_count_hint, int) and output_file_count_hint >= 0 and len(files) != output_file_count_hint:
        _add_failure(
            errors,
            failure_codes,
            code="OUTPUT_FILE_COUNT_MISMATCH",
            message=f"output file count {len(files)} does not match contract output_file_count_hint {output_file_count_hint}",
            expected=output_file_count_hint,
            actual=len(files),
        )
    if filename_hints:
        produced = {path.name for path in files}
        missing = [name for name in filename_hints if name not in produced]
        if missing:
            _add_failure(
                errors,
                failure_codes,
                code="OUTPUT_FILENAME_MISMATCH",
                message=f"expected output filenames are missing: {missing}",
                expected=filename_hints,
                actual=sorted(produced),
            )


def _validate_input_mutation(
    *,
    input_files: Iterable[str | Path],
    input_hashes_before: dict[str, str],
    allowed_mutation: dict[str, Any],
    errors: list[str],
    failure_codes: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    if allowed_mutation.get("may_modify_input_files", False):
        return []
    checks: list[dict[str, Any]] = []
    for input_file in input_files:
        path = Path(input_file)
        before = input_hashes_before.get(str(path))
        record = {"path": str(path), "before_sha256": before, "exists_after": path.is_file()}
        if before and path.is_file():
            after = file_sha256(path)
            record["after_sha256"] = after
            record["unchanged"] = before == after
            if before != after:
                _add_failure(
                    errors,
                    failure_codes,
                    code="INPUT_MUTATED",
                    message=f"input file was modified: {path}",
                    path=str(path),
                )
        elif before:
            record["unchanged"] = False
            _add_failure(
                errors,
                failure_codes,
                code="INPUT_MISSING_AFTER_EXECUTION",
                message=f"input file missing after execution: {path}",
                path=str(path),
            )
        checks.append(record)
    return checks


def _validate_dataframe_contract(
    *,
    df: pd.DataFrame,
    df_columns: list[str],
    row_count: int,
    schema_constraints: dict[str, Any],
    row_constraints: dict[str, Any],
    sort_constraints: dict[str, Any],
    top_k_constraints: dict[str, Any],
    dedup_constraints: dict[str, Any],
    groupby_constraints: dict[str, Any],
    join_constraints: dict[str, Any],
    join_cardinality: dict[str, Any],
    errors: list[str],
    failure_codes: list[dict[str, Any]],
    warnings: list[str],
) -> None:
    mentioned = schema_constraints.get("mentioned_columns", [])
    if schema_constraints.get("mentioned_columns_must_exist") and isinstance(mentioned, list):
        missing = [column for column in mentioned if column not in df_columns]
        if missing:
            _add_failure(
                errors,
                failure_codes,
                code="MENTIONED_COLUMNS_MISSING",
                message=f"mentioned contract columns missing from output: {missing}",
                expected=mentioned,
                actual=df_columns,
            )
    helper_columns = _helper_output_columns(df_columns)
    if helper_columns:
        _add_failure(
            errors,
            failure_codes,
            code="OUTPUT_HELPER_COLUMNS_PRESENT",
            message=f"output contains helper/index columns: {helper_columns}",
            actual=helper_columns,
        )

    exact_columns = schema_constraints.get("exact_projection_columns", [])
    if schema_constraints.get("exact_projection_requested") and isinstance(exact_columns, list) and exact_columns:
        if df_columns != exact_columns:
            _add_failure(
                errors,
                failure_codes,
                code="EXACT_SCHEMA_MISMATCH",
                message=f"output columns {df_columns} do not match exact_projection_columns {exact_columns}",
                expected=exact_columns,
                actual=df_columns,
            )

    primary_columns = schema_constraints.get("primary_input_columns", [])
    if (
        schema_constraints.get("preserve_input_column_order_hint")
        and isinstance(primary_columns, list)
        and primary_columns
    ):
        output_positions = [df_columns.index(column) for column in primary_columns if column in df_columns]
        if output_positions != sorted(output_positions):
            warnings.append("primary input column order appears changed")

    if row_constraints.get("preserve_primary_input_row_count_hint"):
        expected_rows = row_constraints.get("primary_input_row_count")
        if isinstance(expected_rows, int) and row_count != expected_rows:
            _add_failure(
                errors,
                failure_codes,
                code="ROW_COUNT_MISMATCH",
                message=f"row count {row_count} does not match contract primary_input_row_count {expected_rows}",
                expected=expected_rows,
                actual=row_count,
            )

    if top_k_constraints.get("top_k_requested"):
        expected_k = top_k_constraints.get("k")
        if isinstance(expected_k, int) and expected_k >= 0 and row_count > expected_k:
            _add_failure(
                errors,
                failure_codes,
                code="TOP_K_ROW_COUNT_EXCEEDED",
                message=f"row count {row_count} exceeds top_k contract k={expected_k}",
                expected=expected_k,
                actual=row_count,
            )

    if dedup_constraints.get("dedup_requested"):
        key_hints = [
            str(column)
            for column in dedup_constraints.get("dedup_key_hints", []) or []
            if str(column) in df.columns
        ]
        if key_hints:
            duplicate_count = int(df.duplicated(subset=key_hints, keep=False).sum())
            if duplicate_count:
                _add_failure(
                    errors,
                    failure_codes,
                    code="DUPLICATE_ROWS_REMAIN",
                    message=f"deduplicated output still has {duplicate_count} rows duplicated by keys {key_hints}",
                    keys=key_hints,
                    actual=duplicate_count,
                )
            expected_unique_count = dedup_constraints.get("key_unique_count_hint")
            if (
                dedup_constraints.get("row_count_checkable")
                and isinstance(expected_unique_count, int)
                and row_count != expected_unique_count
            ):
                _add_failure(
                    errors,
                    failure_codes,
                    code="DEDUP_ROW_COUNT_MISMATCH",
                    message=f"deduplicated output row count {row_count} does not match key_unique_count_hint {expected_unique_count}",
                    expected=expected_unique_count,
                    actual=row_count,
                    keys=key_hints,
                )
        else:
            warnings.append("deduplication requested but no dedup_key_hints exist in output")

    if groupby_constraints.get("groupby_requested"):
        key_hints = [
            str(column)
            for column in groupby_constraints.get("group_key_hints", []) or []
            if str(column) in df.columns
        ]
        if key_hints:
            duplicate_count = int(df.duplicated(subset=key_hints, keep=False).sum())
            if duplicate_count:
                _add_failure(
                    errors,
                    failure_codes,
                    code="GROUPBY_KEY_DUPLICATES_REMAIN",
                    message=f"grouped output still has {duplicate_count} rows duplicated by group keys {key_hints}",
                    keys=key_hints,
                    actual=duplicate_count,
                )
            expected_group_count = groupby_constraints.get("group_count_hint")
            if (
                groupby_constraints.get("row_count_checkable")
                and isinstance(expected_group_count, int)
                and row_count != expected_group_count
            ):
                _add_failure(
                    errors,
                    failure_codes,
                    code="GROUPBY_ROW_COUNT_MISMATCH",
                    message=f"grouped output row count {row_count} does not match group_count_hint {expected_group_count}",
                    expected=expected_group_count,
                    actual=row_count,
                    keys=key_hints,
                )
        else:
            warnings.append("groupby requested but no group_key_hints exist in output")

    if sort_constraints.get("sort_requested"):
        sort_columns = sort_constraints.get("sort_columns_hint", [])
        direction = sort_constraints.get("direction_hint", "")
        if isinstance(sort_columns, list) and sort_columns:
            sort_column = next((column for column in sort_columns if column in df.columns), "")
            if sort_column:
                series = df[sort_column]
                if direction == "descending":
                    sorted_ok = series.reset_index(drop=True).equals(
                        series.sort_values(ascending=False, kind="stable").reset_index(drop=True)
                    )

                elif direction == "ascending":
                    sorted_ok = series.reset_index(drop=True).equals(
                        series.sort_values(ascending=True, kind="stable").reset_index(drop=True)
                    )
                else:
                    sorted_ok = True
                if not sorted_ok:
                    _add_failure(
                        errors,
                        failure_codes,
                        code="SORT_ORDER_VIOLATION",
                        message=f"output is not sorted by {sort_column} {direction}",
                        column=sort_column,
                        expected=direction,
                    )
            else:
                warnings.append("sort requested but no sort_columns_hint exists in output")

    if join_cardinality.get("join_cardinality_checkable"):
        left_rows = join_cardinality.get("left_row_count")
        right_rows = join_cardinality.get("right_row_count")
        join_type = join_constraints.get("join_type_hint", "")
        if isinstance(left_rows, int) and isinstance(right_rows, int):
            max_rows = left_rows * right_rows
            if row_count > max_rows:
                _add_failure(
                    errors,
                    failure_codes,
                    code="JOIN_CARTESIAN_BOUND_EXCEEDED",
                    message=f"join output row count {row_count} exceeds cartesian bound {max_rows}",
                    expected=max_rows,
                    actual=row_count,
                )
            strict_preservation = bool(join_cardinality.get("strict_join_row_preservation_allowed", False))
            if join_type == "left" and strict_preservation and row_count < left_rows:
                _add_failure(
                    errors,
                    failure_codes,
                    code="LEFT_JOIN_ROW_COUNT_TOO_LOW",
                    message=f"left join output row count {row_count} is less than left row count {left_rows}",
                    expected=left_rows,
                    actual=row_count,
                )
            if (
                join_type == "left"
                and strict_preservation
                and join_cardinality.get("right_key_unique_hint")
                and row_count != left_rows
            ):
                _add_failure(
                    errors,
                    failure_codes,
                    code="LEFT_JOIN_UNIQUE_RIGHT_ROW_COUNT_MISMATCH",
                    message=f"left join with unique right key should preserve left row count {left_rows}, got {row_count}",
                    expected=left_rows,
                    actual=row_count,
                )
            if join_type == "inner" and strict_preservation and (
                join_cardinality.get("left_key_unique_hint")
                or join_cardinality.get("right_key_unique_hint")
            ):
                upper = min(left_rows, right_rows)
                if row_count > upper:
                    _add_failure(
                        errors,
                        failure_codes,
                        code="INNER_JOIN_UNIQUE_KEY_BOUND_EXCEEDED",
                        message=f"inner join output row count {row_count} exceeds unique-key bound {upper}",
                        expected=upper,
                        actual=row_count,
                    )


def _validate_workbook_contract(
    *,
    sheet_names: list[str],
    excel_range_constraints: dict[str, Any],
    input_files: list[str | Path],
    output_file: Path,
    errors: list[str],
    failure_codes: list[dict[str, Any]],
    warnings: list[str],
) -> None:
    if not excel_range_constraints.get("range_inspection_requested"):
        return
    available = [
        str(name)
        for name in excel_range_constraints.get("available_sheet_names", []) or []
        if name
    ]
    mentioned = [
        str(name)
        for name in excel_range_constraints.get("mentioned_sheet_names", []) or []
        if name
    ]
    if available:
        missing = [name for name in available if name not in sheet_names]
        if missing:
            _add_failure(
                errors,
                failure_codes,
                code="WORKBOOK_SHEETS_MISSING",
                message=f"output workbook is missing input sheets: {missing}",
                expected=available,
                actual=sheet_names,
            )
    if mentioned:
        missing_mentioned = [name for name in mentioned if name not in sheet_names]
        if missing_mentioned:
            _add_failure(
                errors,
                failure_codes,
                code="WORKBOOK_TARGET_SHEET_MISSING",
                message=f"output workbook is missing mentioned target sheets: {missing_mentioned}",
                expected=mentioned,
                actual=sheet_names,
            )
    if not sheet_names:
        warnings.append("workbook range inspection requested but output workbook has no visible sheets")
    _validate_formula_preservation(
        input_files=input_files,
        output_file=output_file,
        sheet_names=sheet_names,
        excel_range_constraints=excel_range_constraints,
        errors=errors,
        failure_codes=failure_codes,
        warnings=warnings,
    )


def _validate_formula_preservation(
    *,
    input_files: list[str | Path],
    output_file: Path,
    sheet_names: list[str],
    excel_range_constraints: dict[str, Any],
    errors: list[str],
    failure_codes: list[dict[str, Any]],
    warnings: list[str],
) -> None:
    formula_refs = [
        str(ref)
        for ref in excel_range_constraints.get("formula_preserve_refs", []) or []
        if ref
    ]
    if not formula_refs:
        return
    input_workbook_path = next(
        (
            Path(path)
            for path in input_files
            if Path(path).suffix.lower() in {".xlsx", ".xlsm"} and Path(path).is_file()
        ),
        None,
    )
    if input_workbook_path is None:
        warnings.append("formula preservation requested but no readable input workbook was provided")
        return
    mentioned_sheets = [
        str(name)
        for name in excel_range_constraints.get("mentioned_sheet_names", []) or []
        if name
    ]
    try:
        input_wb = load_workbook(input_workbook_path, data_only=False)
        output_wb = load_workbook(output_file, data_only=False)
        candidate_sheets = mentioned_sheets or [input_wb.sheetnames[0]]
        changed: list[dict[str, Any]] = []
        for sheet_name in candidate_sheets:
            if sheet_name not in input_wb.sheetnames or sheet_name not in sheet_names:
                continue
            input_sheet = input_wb[sheet_name]
            output_sheet = output_wb[sheet_name]
            for ref in formula_refs:
                before = input_sheet[ref].value
                after = output_sheet[ref].value
                if isinstance(before, str) and before.startswith("=") and before != after:
                    changed.append({"sheet": sheet_name, "cell": ref, "expected_formula": before, "actual": after})
        input_wb.close()
        output_wb.close()
        if changed:
            _add_failure(
                errors,
                failure_codes,
                code="WORKBOOK_FORMULA_CHANGED",
                message=f"output workbook changed formulas that the public task asked to preserve: {changed}",
                actual=changed,
            )
    except Exception as exc:
        warnings.append(f"formula preservation check could not be completed: {exc}")


def _helper_output_columns(columns: list[str]) -> list[str]:
    helper_names = {"_merge", "__index_level_0__"}
    helpers = []
    for column in columns:
        name = str(column)
        if name in helper_names or name.startswith("Unnamed: "):
            helpers.append(name)
    return helpers
