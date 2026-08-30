from __future__ import annotations

import re
from datetime import date, datetime
from pathlib import Path
from typing import Any

from openpyxl import load_workbook
from openpyxl.utils import range_boundaries

from .intent_classification import public_directive_text
from .workbook_mutation_evidence import review_workbook_mutation_evidence


def review_workbook_output_evidence(
    *,
    task_objective: str,
    raw_paths: list[Path],
    processed_files: list[str],
    workbook_task_contract: dict[str, Any] | None = None,
    tabular_ir: dict[str, Any] | None = None,
    semantic_contract: dict[str, Any] | None = None,
    semantic_transaction_report: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Check public workbook evidence before accepting a workbook artifact.

    This uses only the public input workbook, public task text/contract, and
    generated output workbook. It does not score values against gold.
    """

    raw_workbook = _first_workbook(raw_paths)
    output_workbook = _first_workbook([Path(path) for path in processed_files])
    target_ranges = _target_ranges(task_objective, workbook_task_contract or {})
    target_ranges.extend(_semantic_contract_ranges(semantic_contract or {}))
    target_ranges = _dedupe(target_ranges)
    formula_target_ranges = _semantic_contract_ranges(
        semantic_contract or {},
        value_kinds={"formula"},
    )
    if raw_workbook and target_ranges:
        target_ranges = _bind_unsheeted_ranges(raw_workbook, target_ranges)
    report: dict[str, Any] = {
        "schema_version": "dataflow.sdk_workbook_evidence.v1",
        "valid": True,
        "applies": bool(raw_workbook and output_workbook),
        "raw_workbook": str(raw_workbook) if raw_workbook else "",
        "output_workbook": str(output_workbook) if output_workbook else "",
        "target_ranges": [f"{sheet}!{a1_range}" for sheet, a1_range in target_ranges],
        "blocking_issues": [],
        "warnings": [],
        "changed_target_cells": [],
        "changed_target_cell_count": 0,
        "public_semantic_checks": [],
    }
    if not raw_workbook or not output_workbook:
        return report

    semantic_check = _semantic_transaction_check(semantic_transaction_report or {})
    if semantic_check.get("applies"):
        report["public_semantic_checks"].append(semantic_check)
        if semantic_check.get("valid") is False:
            report["valid"] = False

    semantic_scope = _semantic_mutation_scope(semantic_contract or {})
    mutation_report = review_workbook_mutation_evidence(
        task_objective=task_objective,
        raw_workbook=raw_workbook,
        output_workbook=output_workbook,
        target_ranges=target_ranges,
        workbook_task_contract=(
            {"workbook_mutation_scope": semantic_scope}
            if semantic_scope
            else workbook_task_contract or {}
        ),
        tabular_ir=tabular_ir or {},
    )
    report["public_semantic_checks"].append(mutation_report)
    if mutation_report.get("valid") is False:
        report["valid"] = False
    _promote_nested_blockers(report)
    if not target_ranges:
        return report

    try:
        raw_wb = load_workbook(raw_workbook, data_only=False)
        out_wb = load_workbook(output_workbook, data_only=False)
    except Exception as exc:
        report["valid"] = False
        report["blocking_issues"].append(
            {
                "code": "workbook_evidence_unreadable",
                "message": f"Could not read workbook evidence: {type(exc).__name__}: {exc}",
            }
        )
        return report

    changed: list[str] = []
    missing: list[str] = []
    for sheet_name, a1_range in target_ranges:
        if sheet_name not in out_wb.sheetnames:
            missing.append(f"{sheet_name}!{a1_range}")
            continue
        raw_ws = raw_wb[sheet_name] if sheet_name in raw_wb.sheetnames else None
        out_ws = out_wb[sheet_name]
        try:
            min_col, min_row, max_col, max_row = range_boundaries(a1_range)
        except ValueError:
            missing.append(f"{sheet_name}!{a1_range}")
            continue
        for row in range(min_row, max_row + 1):
            for col in range(min_col, max_col + 1):
                out_cell = out_ws.cell(row=row, column=col)
                if raw_ws is None:
                    if _has_nonblank_value(out_cell.value):
                        changed.append(f"{sheet_name}!{out_cell.coordinate}")
                    continue
                raw_cell = raw_ws.cell(row=row, column=col)
                if _cell_changed(raw_cell, out_cell):
                    changed.append(f"{sheet_name}!{out_cell.coordinate}")
    report["changed_target_cells"] = changed[:200]
    report["changed_target_cell_count"] = len(changed)
    if missing:
        report["valid"] = False
        report["blocking_issues"].append(
            {
                "code": "workbook_target_range_missing",
                "message": "One or more public target ranges could not be inspected in the output workbook.",
                "evidence": missing,
            }
        )
    if not changed and not _semantic_target_effect(report):
        report["valid"] = False
        report["blocking_issues"].append(
            {
                "code": "workbook_target_range_unchanged",
                "message": "The output workbook did not change any value/style/formula in the public target range.",
                "evidence": report["target_ranges"],
                "repair_hint": "Bind the target sheet/range from public text and write the requested values/styles there.",
            }
        )
    for semantic_report in (
        _review_continuation_target_preservation(
            task_objective=task_objective,
            raw_workbook=raw_workbook,
            output_workbook=output_workbook,
            target_ranges=target_ranges,
        ),
        _review_formula_static_targets(
            task_objective=task_objective,
            raw_workbook=raw_workbook,
            output_workbook=output_workbook,
            target_ranges=formula_target_ranges or target_ranges,
        ),
        _review_formula_guard_preservation(
            task_objective=task_objective,
            raw_workbook=raw_workbook,
            output_workbook=output_workbook,
            target_ranges=formula_target_ranges or target_ranges,
        ),
        _review_header_case_static_labels(
            task_objective=task_objective,
            raw_workbook=raw_workbook,
            output_workbook=output_workbook,
            target_ranges=target_ranges,
        ),
        _review_target_formula_errors(
            task_objective=task_objective,
            output_workbook=output_workbook,
            target_ranges=formula_target_ranges or target_ranges,
        ),
        _review_numeric_display_literals(
            task_objective=task_objective,
            raw_workbook=raw_workbook,
            output_workbook=output_workbook,
            target_ranges=target_ranges,
        ),
        _review_date_text_cells(
            task_objective=task_objective,
            raw_workbook=raw_workbook,
            output_workbook=output_workbook,
            target_ranges=target_ranges,
        ),
        _review_whitespace_blank_cells(
            task_objective=task_objective,
            output_workbook=output_workbook,
            target_ranges=target_ranges,
        ),
    ):
        if semantic_report.get("applies"):
            report["public_semantic_checks"].append(semantic_report)
            if semantic_report.get("valid") is False:
                report["valid"] = False
    _promote_nested_blockers(report)
    return report


def _semantic_contract_ranges(
    contract: dict[str, Any],
    *,
    value_kinds: set[str] | None = None,
) -> list[tuple[str, str]]:
    """Use only binding or high-confidence ranges from the public compiler."""

    ranges: list[tuple[str, str]] = []
    for item in contract.get("write_set") or []:
        if not isinstance(item, dict):
            continue
        if value_kinds is not None and str(item.get("value_kind") or "") not in value_kinds:
            continue
        if not item.get("binding") and str(item.get("confidence") or "") != "high":
            continue
        sheet = str(item.get("sheet") or "")
        a1_range = str(item.get("a1_range") or "").replace("$", "").upper()
        if sheet and re.fullmatch(r"[A-Z]{1,3}\d+(?::[A-Z]{1,3}\d+)?", a1_range):
            ranges.append((sheet, a1_range))
    return ranges


def _semantic_mutation_scope(contract: dict[str, Any]) -> dict[str, Any]:
    operation_family = str(contract.get("operation_family") or "")
    operation_capabilities = {
        str(item)
        for item in contract.get("operation_capabilities") or []
        if str(item)
    }
    write_set = [
        item
        for item in contract.get("write_set") or []
        if isinstance(item, dict)
        and (item.get("binding") or str(item.get("confidence") or "") == "high")
    ]
    requests_new_sheet = operation_family == "new_sheet" or "new_sheet" in operation_capabilities
    if requests_new_sheet and not write_set:
        return {
            "mode": "new_sheet_only",
            "source": "compiled_public_semantic_contract",
            "allowed_facets": ["sheet_set"],
        }
    if not write_set:
        return {}
    facets = {
        str(facet)
        for item in write_set
        for facet in item.get("allowed_facets") or []
        if str(facet)
    }
    formatting = contract.get("formatting_contract")
    if isinstance(formatting, dict) and formatting.get("mode") == "dynamic_conditional_formatting":
        facets.add("conditional_formats")
    if requests_new_sheet:
        facets.update({"sheet_set", "sheet_order"})
    return {
        "mode": "local_ranges",
        "source": "compiled_public_semantic_contract",
        "allowed_facets": sorted(facets),
    }


def _semantic_target_effect(report: dict[str, Any]) -> bool:
    for check in report.get("public_semantic_checks") or []:
        if not isinstance(check, dict) or check.get("valid") is not True:
            continue
        evidence = check.get("evidence")
        if isinstance(evidence, dict) and (
            (evidence.get("dynamic_conditional_formatting") or {}).get("valid")
            or (evidence.get("derived_column_contract") or {}).get("valid")
        ):
            return True
    return False


def _semantic_transaction_check(report: dict[str, Any]) -> dict[str, Any]:
    if not report:
        return {"applies": False, "valid": True, "blocking_issues": []}
    if report.get("applicable") is False:
        return {
            "schema_version": "dataflow.sdk_workbook_semantic_transaction_check.v1",
            "applies": False,
            "valid": True,
            "blocking_issues": [],
            "warnings": list(report.get("warnings") or []),
            "reason": str(report.get("commit_reason") or "not_applicable"),
        }
    final = report.get("final_validation")
    if not isinstance(final, dict):
        final = report.get("initial_validation")
    if not isinstance(final, dict):
        return {
            "schema_version": "dataflow.sdk_workbook_semantic_transaction_check.v1",
            "applies": True,
            "valid": False,
            "blocking_issues": [
                {
                    "code": "workbook_semantic_transaction_missing_validation",
                    "message": "The semantic workbook transaction produced no validation report.",
                }
            ],
        }
    blockers = [
        dict(item)
        for key in ("hard_violations", "repairable_violations")
        for item in final.get(key) or []
        if isinstance(item, dict)
    ]
    return {
        "schema_version": "dataflow.sdk_workbook_semantic_transaction_check.v1",
        "applies": True,
        "valid": not blockers,
        "blocking_issues": blockers,
        "warnings": list(final.get("warnings") or []),
        "evidence": dict(final.get("evidence") or {}),
        "committed_local_repair": bool(report.get("committed")),
        "local_repair_action_count": len(report.get("actions") or []),
    }


def _review_continuation_target_preservation(
    *,
    task_objective: str,
    raw_workbook: Path,
    output_workbook: Path,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    check = _empty_semantic_check("workbook_continuation_target_preservation_evidence")
    task_lower = public_directive_text(task_objective).lower()
    if re.search(r"\b(?:overwrite|replace|recalculate|recompute|refresh|clear)\b[^.\n]{0,80}\b(?:existing|all|entire|target)\b", task_lower):
        return check
    try:
        raw_wb = load_workbook(raw_workbook, data_only=False)
        out_wb = load_workbook(output_workbook, data_only=False)
    except Exception as exc:
        check["applies"] = True
        check["valid"] = False
        check["blocking_issues"].append(
            {
                "code": "workbook_continuation_evidence_unreadable",
                "message": f"Could not inspect continuation target evidence: {type(exc).__name__}: {exc}",
            }
        )
        return check

    strong_continuation = bool(
        re.search(
            r"\b(?:completed|existing|current)\b[^.\n]{0,120}\b(?:rows?|results?|table|sample|reference)\b"
            r"|\b(?:continue|complete|fill)\b[^.\n]{0,120}\b(?:missing|remaining|rest|blank)\b"
            r"|\bmissing information\b|\badd(?:ing)?\b[^.\n]{0,80}\bbottom\b"
            r"|\bsample (?:sheet|rows?|results?) (?:for|as) reference\b",
            task_lower,
        )
    )
    expanding_populated_target = False
    for sheet_name, a1_range in target_ranges:
        if sheet_name not in raw_wb.sheetnames:
            continue
        try:
            _min_col, min_row, _max_col, max_row = range_boundaries(a1_range)
        except ValueError:
            continue
        raw_ws = raw_wb[sheet_name]
        if raw_ws.max_row >= min_row + 1 and max_row > raw_ws.max_row:
            expanding_populated_target = True
            break
    expansion_continuation = bool(
        expanding_populated_target
        and re.search(r"\b(?:merge|combine|consolidat\w*|append|add|results?)\b", task_lower)
    )
    if not (strong_continuation or expansion_continuation):
        return check

    issues: list[dict[str, Any]] = []
    protected_nonblank_count = 0
    for sheet_name, a1_range in target_ranges:
        if sheet_name not in raw_wb.sheetnames or sheet_name not in out_wb.sheetnames:
            continue
        raw_ws = raw_wb[sheet_name]
        out_ws = out_wb[sheet_name]
        for row, col in _iter_range_cells(a1_range):
            raw_cell = raw_ws.cell(row=row, column=col)
            if not _has_nonblank_value(raw_cell.value):
                continue
            protected_nonblank_count += 1
            out_cell = out_ws.cell(row=row, column=col)
            if raw_cell.value == out_cell.value:
                continue
            issues.append(
                {
                    "code": "workbook_existing_target_value_overwritten_in_continuation",
                    "cell": f"{sheet_name}!{out_cell.coordinate}",
                    "message": "A public nonblank target value was overwritten in a continuation/completion task.",
                    "original_value": raw_cell.value,
                    "output_value": out_cell.value,
                    "repair_hint": (
                        "Restore existing nonblank target values and row order; fill only blank targets or append unseen keys "
                        "unless the public task explicitly requests overwrite/recalculation/sorting."
                    ),
                }
            )
            if len(issues) >= 20:
                break
        if len(issues) >= 20:
            break
    check["applies"] = protected_nonblank_count > 0
    check["evidence"] = {
        "protected_nonblank_target_cells": protected_nonblank_count,
        "changed_protected_cells": len(issues),
        "strong_continuation_language": strong_continuation,
        "expanding_populated_target": expanding_populated_target,
    }
    if issues:
        check["valid"] = False
        check["blocking_issues"] = issues
    return check


def _review_formula_static_targets(
    *,
    task_objective: str,
    raw_workbook: Path,
    output_workbook: Path,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    check = _empty_semantic_check("workbook_formula_static_target_evidence")
    task_lower = public_directive_text(task_objective).lower()
    full_task_lower = (task_objective or "").lower()
    formula_requested = _task_requests_formula_output(task_lower)
    if _task_requests_static_values(full_task_lower) or _task_allows_non_formula_route(full_task_lower):
        return check
    try:
        raw_wb = load_workbook(raw_workbook, data_only=False)
        out_wb = load_workbook(output_workbook, data_only=False)
    except Exception as exc:
        check["applies"] = True
        check["valid"] = False
        check["blocking_issues"].append(
            {
                "code": "workbook_formula_static_evidence_unreadable",
                "message": f"Could not inspect workbook formulas: {type(exc).__name__}: {exc}",
            }
        )
        return check

    issues: list[dict[str, Any]] = []
    scanned_cells = 0
    raw_formula_cells = 0
    static_target_cells = 0
    for sheet_name, a1_range in target_ranges:
        if sheet_name not in raw_wb.sheetnames or sheet_name not in out_wb.sheetnames:
            continue
        raw_ws = raw_wb[sheet_name]
        out_ws = out_wb[sheet_name]
        for row, col in _iter_range_cells(a1_range):
            scanned_cells += 1
            raw_cell = raw_ws.cell(row=row, column=col)
            out_cell = out_ws.cell(row=row, column=col)
            raw_formula = _is_formula_text(raw_cell.value)
            out_formula = _is_formula_text(out_cell.value)
            if raw_formula:
                raw_formula_cells += 1
            if out_formula:
                continue
            if not (formula_requested or raw_formula):
                continue
            if not (raw_formula or _has_nonblank_value(out_cell.value)):
                continue
            static_target_cells += 1
            issues.append(
                {
                    "code": "workbook_formula_expected_but_static_target",
                    "cell": f"{sheet_name}!{out_cell.coordinate}",
                    "message": "Public task or prior target evidence indicates formula output, but the target cell is static or blank.",
                    "repair_hint": "Write an Excel-compatible formula in the target cell and preserve the public formula route unless the task explicitly asks for static values.",
                }
            )
            if len(issues) >= 20:
                break
        if len(issues) >= 20:
            break

    check["applies"] = bool(formula_requested or raw_formula_cells)
    check["evidence"] = {
        "target_range_count": len(target_ranges),
        "scanned_cell_count": scanned_cells,
        "raw_formula_cell_count": raw_formula_cells,
        "static_target_cell_count": static_target_cells,
    }
    if issues:
        check["valid"] = False
        check["blocking_issues"] = issues
    return check


def _review_header_case_static_labels(
    *,
    task_objective: str,
    raw_workbook: Path,
    output_workbook: Path,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    check = _empty_semantic_check("workbook_header_label_case_evidence")
    task_lower = public_directive_text(task_objective).lower()
    if not _task_mentions_header_label_binding(task_lower) or _task_requests_case_normalization(task_lower):
        return check
    try:
        raw_wb = load_workbook(raw_workbook, data_only=False)
        out_wb = load_workbook(output_workbook, data_only=False)
    except Exception as exc:
        check["applies"] = True
        check["valid"] = False
        check["blocking_issues"].append(
            {
                "code": "workbook_header_case_evidence_unreadable",
                "message": f"Could not inspect workbook labels: {type(exc).__name__}: {exc}",
            }
        )
        return check

    raw_label_map = _raw_casefold_label_map(raw_wb)
    if not raw_label_map:
        return check

    issues: list[dict[str, Any]] = []
    scanned_cells = 0
    mismatch_cells = 0
    for sheet_name, a1_range in target_ranges:
        if sheet_name not in out_wb.sheetnames:
            continue
        out_ws = out_wb[sheet_name]
        for row, col in _iter_range_cells(a1_range):
            scanned_cells += 1
            out_cell = out_ws.cell(row=row, column=col)
            value = out_cell.value
            if _is_formula_text(value) or not isinstance(value, str) or not value.strip():
                continue
            variants = raw_label_map.get(value.casefold(), set())
            if not variants or value in variants:
                continue
            mismatch_cells += 1
            issues.append(
                {
                    "code": "workbook_header_label_case_mismatch",
                    "cell": f"{sheet_name}!{out_cell.coordinate}",
                    "message": "Target label differs only by case from a public workbook label/header.",
                    "observed": value,
                    "public_label_variants": sorted(variants)[:5],
                    "repair_hint": "Bind output labels to the exact public workbook header/source label text and case; do not paraphrase or recase labels unless requested.",
                }
            )
            if len(issues) >= 20:
                break
        if len(issues) >= 20:
            break

    check["applies"] = bool(scanned_cells and raw_label_map)
    check["evidence"] = {
        "target_range_count": len(target_ranges),
        "scanned_cell_count": scanned_cells,
        "raw_casefold_label_count": len(raw_label_map),
        "mismatch_cell_count": mismatch_cells,
    }
    if issues:
        check["valid"] = False
        check["blocking_issues"] = issues
    return check


def _review_formula_guard_preservation(
    *,
    task_objective: str,
    raw_workbook: Path,
    output_workbook: Path,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    check = _empty_semantic_check("workbook_formula_guard_preservation_evidence")
    task_lower = (task_objective or "").lower()
    if _task_requests_static_values(task_lower) or _task_allows_formula_guard_drop(task_lower):
        return check
    try:
        raw_wb = load_workbook(raw_workbook, data_only=False)
        out_wb = load_workbook(output_workbook, data_only=False)
    except Exception as exc:
        check["applies"] = True
        check["valid"] = False
        check["blocking_issues"].append(
            {
                "code": "workbook_formula_guard_evidence_unreadable",
                "message": f"Could not inspect workbook formula guards: {type(exc).__name__}: {exc}",
            }
        )
        return check

    issues: list[dict[str, Any]] = []
    scanned_cells = 0
    raw_blank_guard_cells = 0
    dropped_guard_cells = 0
    for sheet_name, a1_range in target_ranges:
        if sheet_name not in raw_wb.sheetnames or sheet_name not in out_wb.sheetnames:
            continue
        raw_ws = raw_wb[sheet_name]
        out_ws = out_wb[sheet_name]
        for row, col in _iter_range_cells(a1_range):
            scanned_cells += 1
            raw_cell = raw_ws.cell(row=row, column=col)
            out_cell = out_ws.cell(row=row, column=col)
            raw_formula = _formula_text(raw_cell.value)
            out_formula = _formula_text(out_cell.value)
            if not raw_formula or not out_formula:
                continue
            if not _formula_has_blank_guard(raw_formula):
                continue
            raw_blank_guard_cells += 1
            if _formula_has_blank_guard(out_formula):
                continue
            dropped_guard_cells += 1
            issues.append(
                {
                    "code": "workbook_formula_blank_guard_dropped",
                    "cell": f"{sheet_name}!{out_cell.coordinate}",
                    "message": "The prior public target formula had an explicit blank/empty guard, but the repaired formula dropped it.",
                    "repair_hint": "Restore the original blank/empty guard while making the smallest formula change required by the task.",
                }
            )
            if len(issues) >= 20:
                break
        if len(issues) >= 20:
            break

    check["applies"] = bool(raw_blank_guard_cells)
    check["evidence"] = {
        "target_range_count": len(target_ranges),
        "scanned_cell_count": scanned_cells,
        "raw_blank_guard_cell_count": raw_blank_guard_cells,
        "dropped_guard_cell_count": dropped_guard_cells,
    }
    if issues:
        check["valid"] = False
        check["blocking_issues"] = issues
    return check


def _first_workbook(paths: list[Path]) -> Path | None:
    for path in paths:
        candidate = Path(path)
        if candidate.is_file() and candidate.suffix.lower() in {".xlsx", ".xlsm", ".xls"}:
            return candidate
    return None


def _target_ranges(task_objective: str, workbook_task_contract: dict[str, Any]) -> list[tuple[str, str]]:
    ranges: list[tuple[str, str]] = []
    active_task = public_directive_text(task_objective)
    target_sheets = _target_sheet_names(active_task, workbook_task_contract)
    constraints = (workbook_task_contract.get("task_contract") or {}).get("excel_range_constraints")
    if not isinstance(constraints, dict):
        constraints = workbook_task_contract.get("excel_range_constraints")
    if isinstance(constraints, dict):
        for key in ("public_target_ranges", "public_write_set"):
            for item in constraints.get(key, []) or []:
                parsed = _parse_sheet_range(str(item))
                if parsed:
                    ranges.append(parsed)
    for match in re.finditer(
        r"target\s+(?:range|cell)\s*:\s*(?P<range>(?:'[^']+'|[A-Za-z0-9_ .,\-'\u0600-\u06ff]+)!?\$?[A-Z]{1,3}\$?\d+(?::\$?[A-Z]{1,3}\$?\d+)?)",
        active_task,
        flags=re.IGNORECASE,
    ):
        parsed = _parse_sheet_range(match.group("range"))
        if parsed:
            ranges.append(parsed)
    for match in re.finditer(
        r"\b(?:placed|put|write|written|enter|entered|fill|filled)\s+(?:into|in|at|to)?\s*(?:the\s+)?(?:target\s+)?(?:cell\s+|range\s+)?(?P<range>(?:(?:'[^']+'|[A-Za-z0-9_ .,\-'\u0600-\u06ff]+)!)?\$?[A-Z]{1,3}\$?\d+(?::\$?[A-Z]{1,3}\$?\d+)?)",
        active_task,
        flags=re.IGNORECASE,
    ):
        parsed = _parse_sheet_range(match.group("range"))
        if parsed:
            ranges.append(parsed)
    if len(target_sheets) == 1:
        target_sheet = next(iter(target_sheets))
        ranges = [(sheet or target_sheet, a1_range) for sheet, a1_range in ranges]
    return _dedupe(ranges)


def _target_sheet_names(task_objective: str, workbook_task_contract: dict[str, Any]) -> set[str]:
    sheets: set[str] = set()
    constraints = (workbook_task_contract.get("task_contract") or {}).get("excel_range_constraints")
    if not isinstance(constraints, dict):
        constraints = workbook_task_contract.get("excel_range_constraints")
    if isinstance(constraints, dict):
        for item in constraints.get("public_target_sheets", []) or []:
            text = str(item).strip().strip("'")
            if text:
                sheets.add(text)
    for match in re.finditer(
        r"target\s+sheet\s*:\s*(?P<sheet>'[^']+'|[A-Za-z0-9_ .,\-\u0600-\u06ff]+?)(?:\.|\n|$)",
        task_objective or "",
        flags=re.IGNORECASE,
    ):
        text = match.group("sheet").strip().strip("'")
        if text:
            sheets.add(text)
    return sheets


def _parse_sheet_range(value: str) -> tuple[str, str] | None:
    text = value.strip().replace("$", "")
    if "!" in text:
        sheet, a1_range = text.rsplit("!", 1)
        sheet = sheet.strip().strip("'")
    else:
        sheet, a1_range = "", text
    a1_range = a1_range.strip().strip("'")
    if not re.fullmatch(r"[A-Z]{1,3}\d+(?::[A-Z]{1,3}\d+)?", a1_range):
        return None
    return sheet, a1_range


def _bind_unsheeted_ranges(workbook_path: Path, ranges: list[tuple[str, str]]) -> list[tuple[str, str]]:
    if all(sheet for sheet, _ in ranges):
        return ranges
    try:
        wb = load_workbook(workbook_path, read_only=True, data_only=False)
    except Exception:
        return ranges
    if len(wb.sheetnames) != 1:
        return ranges
    only_sheet = wb.sheetnames[0]
    return [(sheet or only_sheet, a1_range) for sheet, a1_range in ranges]


def _cell_changed(raw_cell: Any, out_cell: Any) -> bool:
    # openpyxl style objects from separately loaded workbooks may compare by
    # object identity. The internal style array is stable enough for evidence
    # comparison and avoids treating unchanged default formatting as a change.
    return raw_cell.value != out_cell.value or raw_cell._style != out_cell._style


def _dedupe(ranges: list[tuple[str, str]]) -> list[tuple[str, str]]:
    seen: set[tuple[str, str]] = set()
    result: list[tuple[str, str]] = []
    for item in ranges:
        if item in seen:
            continue
        seen.add(item)
        result.append(item)
    return result


def _promote_nested_blockers(report: dict[str, Any]) -> None:
    existing = {
        str(item.get("code") or "")
        for item in report.get("blocking_issues") or []
        if isinstance(item, dict)
    }
    for check in report.get("public_semantic_checks") or []:
        if not isinstance(check, dict) or not check.get("applies") or check.get("valid") is not False:
            continue
        for issue in check.get("blocking_issues") or []:
            if not isinstance(issue, dict):
                continue
            code = str(issue.get("code") or "workbook_public_evidence_blocked")
            if code in existing:
                continue
            promoted = dict(issue)
            promoted.setdefault("source", check.get("schema_version") or check.get("source") or "workbook_public_evidence")
            report["blocking_issues"].append(promoted)
            existing.add(code)


def _review_target_formula_errors(
    *,
    task_objective: str,
    output_workbook: Path,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    check = _empty_semantic_check("workbook_formula_error_evidence")
    task_lower = (task_objective or "").lower()
    if _task_allows_formula_errors(task_lower):
        return check
    try:
        formula_wb = load_workbook(output_workbook, data_only=False)
        value_wb = load_workbook(output_workbook, data_only=True)
    except Exception as exc:
        check["applies"] = True
        check["valid"] = False
        check["blocking_issues"].append(
            {
                "code": "workbook_formula_evidence_unreadable",
                "message": f"Could not inspect workbook formulas: {type(exc).__name__}: {exc}",
            }
        )
        return check

    issues: list[dict[str, Any]] = []
    scanned_cells = 0
    formula_cells = 0
    for sheet_name, a1_range in target_ranges:
        if sheet_name not in formula_wb.sheetnames or sheet_name not in value_wb.sheetnames:
            continue
        formula_ws = formula_wb[sheet_name]
        value_ws = value_wb[sheet_name]
        for row, col in _iter_range_cells(a1_range):
            scanned_cells += 1
            cell = formula_ws.cell(row=row, column=col)
            cached = value_ws.cell(row=row, column=col).value
            value = cell.value
            coord = f"{sheet_name}!{cell.coordinate}"
            formula_text = _formula_text(value)
            if formula_text:
                formula_cells += 1
                if "_xludf." in formula_text:
                    issues.append(
                        {
                            "code": "workbook_target_formula_unsupported_xludf",
                            "cell": coord,
                            "message": "Target formula contains `_xludf`, which commonly recalculates to #NAME? in supported Excel environments.",
                            "repair_hint": "Use a simpler Excel-compatible formula or computed value based only on public workbook evidence.",
                        }
                    )
                placeholder_issue = _formula_unresolved_placeholder_issue(formula_text)
                if placeholder_issue:
                    issues.append(
                        {
                            "code": "workbook_target_formula_unresolved_placeholder",
                            "cell": coord,
                            "message": placeholder_issue,
                            "repair_hint": "Build the final Excel formula string explicitly; do not save Python template placeholders or `{...}` markers into workbook cells.",
                        }
                    )
                malformed_if_issue = _formula_malformed_if_issue(formula_text)
                if malformed_if_issue:
                    issues.append(
                        {
                            "code": "workbook_target_formula_malformed_if_blank_branch",
                            "cell": coord,
                            "message": malformed_if_issue,
                            "repair_hint": "Use an explicit blank branch such as `\"\"` in IF formulas; do not rely on omitted IF arguments.",
                        }
                    )
                criteria_issue = _formula_criteria_range_expression_issue(formula_text)
                if criteria_issue:
                    issues.append(
                        {
                            "code": "workbook_target_formula_invalid_criteria_range_expression",
                            "cell": coord,
                            "message": criteria_issue,
                            "repair_hint": "SUMIFS/COUNTIFS criteria ranges must be plain ranges. Use SUMPRODUCT, helper columns, or a compatible formula shape for arithmetic/composite criteria.",
                        }
                    )
                time_wrap_issue = _formula_time_wrap_issue(formula_text, task_lower)
                if time_wrap_issue:
                    issues.append(
                        {
                            "code": "workbook_time_subtraction_without_wrap",
                            "cell": coord,
                            "message": time_wrap_issue,
                            "repair_hint": "For clock-time subtraction that may cross midnight, wrap with `MOD(expr+1,1)` or an equivalent 0..1 time normalization.",
                        }
                    )
                dim_issue = _index_match_dimensionality_issue(formula_text)
                if dim_issue:
                    issues.append(
                        {
                            "code": "workbook_index_match_dimensionality_mismatch",
                            "cell": coord,
                            "message": dim_issue,
                            "repair_hint": "When MATCH supplies a column index, INDEX must receive a range wide enough for that column index.",
                        }
                    )
            if _is_formula_error(value) or _is_formula_error(cached):
                issues.append(
                    {
                        "code": "workbook_target_formula_error_value",
                        "cell": coord,
                        "message": f"Target cell evaluates or is set to a spreadsheet error value: {cached if _is_formula_error(cached) else value}",
                        "repair_hint": "Repair the formula/value in the target cell so the public workbook target range does not contain formula errors.",
                    }
                )
            if len(issues) >= 20:
                break
        if len(issues) >= 20:
            break

    check["applies"] = bool(issues or formula_cells or _task_mentions_formula(task_lower))
    check["evidence"] = {
        "target_range_count": len(target_ranges),
        "scanned_cell_count": scanned_cells,
        "formula_cell_count": formula_cells,
    }
    if issues:
        check["valid"] = False
        check["blocking_issues"] = issues
    return check


def _review_numeric_display_literals(
    *,
    task_objective: str,
    raw_workbook: Path,
    output_workbook: Path,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    check = _empty_semantic_check("workbook_numeric_display_literal_evidence")
    task_lower = public_directive_text(task_objective).lower()
    if not _task_mentions_numeric_display(task_lower):
        return check
    try:
        raw_wb = load_workbook(raw_workbook, data_only=False)
        out_wb = load_workbook(output_workbook, data_only=False)
    except Exception as exc:
        check["applies"] = True
        check["valid"] = False
        check["blocking_issues"].append(
            {
                "code": "workbook_numeric_display_evidence_unreadable",
                "message": f"Could not inspect workbook numeric display evidence: {type(exc).__name__}: {exc}",
            }
        )
        return check

    issues: list[dict[str, Any]] = []
    scanned_cells = 0
    literal_cells = 0
    for sheet_name, a1_range in target_ranges:
        if sheet_name not in raw_wb.sheetnames or sheet_name not in out_wb.sheetnames:
            continue
        raw_ws = raw_wb[sheet_name]
        out_ws = out_wb[sheet_name]
        for row, col in _iter_range_cells(a1_range):
            scanned_cells += 1
            raw_cell = raw_ws.cell(row=row, column=col)
            out_cell = out_ws.cell(row=row, column=col)
            value = out_cell.value
            if not isinstance(value, str) or value.strip() not in {"-", "--"}:
                continue
            if not _cell_has_numeric_display_context(raw_cell, out_cell, task_lower):
                continue
            literal_cells += 1
            issues.append(
                {
                    "code": "workbook_numeric_display_literal_text",
                    "cell": f"{sheet_name}!{out_cell.coordinate}",
                    "message": "Public task asks for numeric display/format semantics, but target cell contains a literal dash text value.",
                    "repair_hint": "Keep the underlying numeric/blank value and use number formatting to display dashes or blanks unless public text explicitly asks for text.",
                }
            )
            if len(issues) >= 20:
                break
        if len(issues) >= 20:
            break

    check["applies"] = bool(scanned_cells and _task_mentions_numeric_display(task_lower))
    check["evidence"] = {
        "target_range_count": len(target_ranges),
        "scanned_cell_count": scanned_cells,
        "literal_display_cell_count": literal_cells,
    }
    if issues:
        check["valid"] = False
        check["blocking_issues"] = issues
    return check


def _review_date_text_cells(
    *,
    task_objective: str,
    raw_workbook: Path,
    output_workbook: Path,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    check = _empty_semantic_check("workbook_date_text_type_evidence")
    task_lower = public_directive_text(task_objective).lower()
    if not _task_mentions_date(task_lower) or _task_requests_text_dates(task_lower):
        return check
    try:
        raw_wb = load_workbook(raw_workbook, data_only=False)
        out_wb = load_workbook(output_workbook, data_only=False)
    except Exception as exc:
        check["applies"] = True
        check["valid"] = False
        check["blocking_issues"].append(
            {
                "code": "workbook_date_type_evidence_unreadable",
                "message": f"Could not inspect workbook date cell types: {type(exc).__name__}: {exc}",
            }
        )
        return check

    issues: list[dict[str, Any]] = []
    scanned_cells = 0
    date_text_cells = 0
    for sheet_name, a1_range in target_ranges:
        if sheet_name not in out_wb.sheetnames:
            continue
        raw_ws = raw_wb[sheet_name] if sheet_name in raw_wb.sheetnames else None
        out_ws = out_wb[sheet_name]
        for row, col in _iter_range_cells(a1_range):
            scanned_cells += 1
            out_cell = out_ws.cell(row=row, column=col)
            value = out_cell.value
            if not isinstance(value, str) or not _looks_like_date_text(value):
                continue
            raw_cell = raw_ws.cell(row=row, column=col) if raw_ws is not None else None
            public_date_context = (
                _is_date_number_format(str(out_cell.number_format or ""))
                or (raw_cell is not None and _is_date_number_format(str(raw_cell.number_format or "")))
                or (raw_cell is not None and isinstance(raw_cell.value, (datetime, date)))
            )
            if not public_date_context:
                continue
            date_text_cells += 1
            issues.append(
                {
                    "code": "workbook_date_like_text_in_date_target",
                    "cell": f"{sheet_name}!{out_cell.coordinate}",
                    "message": "Target date cell was written as text even though public workbook evidence shows date formatting or date values.",
                    "repair_hint": "Preserve the original datetime/Excel serial value and apply number formatting separately; do not stringify dates unless public text asks for text.",
                }
            )
            if len(issues) >= 20:
                break
        if len(issues) >= 20:
            break

    check["applies"] = bool(date_text_cells)
    check["evidence"] = {
        "target_range_count": len(target_ranges),
        "scanned_cell_count": scanned_cells,
        "date_text_cell_count": date_text_cells,
    }
    if issues:
        check["valid"] = False
        check["blocking_issues"] = issues
    return check


def _review_whitespace_blank_cells(
    *,
    task_objective: str,
    output_workbook: Path,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    check = _empty_semantic_check("workbook_blank_text_evidence")
    task_lower = public_directive_text(task_objective).lower()
    if not _task_mentions_blank(task_lower):
        return check
    try:
        out_wb = load_workbook(output_workbook, data_only=False)
    except Exception as exc:
        check["applies"] = True
        check["valid"] = False
        check["blocking_issues"].append(
            {
                "code": "workbook_blank_evidence_unreadable",
                "message": f"Could not inspect workbook blank cells: {type(exc).__name__}: {exc}",
            }
        )
        return check

    issues: list[dict[str, Any]] = []
    scanned_cells = 0
    whitespace_cells = 0
    for sheet_name, a1_range in target_ranges:
        if sheet_name not in out_wb.sheetnames:
            continue
        ws = out_wb[sheet_name]
        for row, col in _iter_range_cells(a1_range):
            scanned_cells += 1
            cell = ws.cell(row=row, column=col)
            value = cell.value
            if isinstance(value, str) and value != "" and value.strip() == "":
                whitespace_cells += 1
                issues.append(
                    {
                        "code": "workbook_blank_requested_but_whitespace_text",
                        "cell": f"{sheet_name}!{cell.coordinate}",
                        "message": "Public task mentions blank/empty cells, but target cell contains whitespace text.",
                        "repair_hint": "Use a true blank cell (`None`) while preserving formatting; do not write spaces or nonbreaking spaces as blanks.",
                    }
                )
                if len(issues) >= 20:
                    break
        if len(issues) >= 20:
            break

    check["applies"] = bool(whitespace_cells)
    check["evidence"] = {
        "target_range_count": len(target_ranges),
        "scanned_cell_count": scanned_cells,
        "whitespace_cell_count": whitespace_cells,
    }
    if issues:
        check["valid"] = False
        check["blocking_issues"] = issues
    return check


def _empty_semantic_check(name: str) -> dict[str, Any]:
    return {
        "schema_version": f"dataflow.sdk_{name}.v1",
        "source": "workbook_public_evidence",
        "applies": False,
        "valid": True,
        "blocking_issues": [],
        "warnings": [],
        "evidence": {},
    }


def _iter_range_cells(a1_range: str, *, max_cells: int = 10000) -> list[tuple[int, int]]:
    try:
        min_col, min_row, max_col, max_row = range_boundaries(a1_range)
    except ValueError:
        return []
    cells: list[tuple[int, int]] = []
    for row in range(min_row, max_row + 1):
        for col in range(min_col, max_col + 1):
            cells.append((row, col))
            if len(cells) >= max_cells:
                return cells
    return cells


def _is_formula_error(value: Any) -> bool:
    return isinstance(value, str) and value.strip().upper() in {
        "#NAME?",
        "#REF!",
        "#VALUE!",
        "#DIV/0!",
        "#N/A",
        "#NUM!",
        "#NULL!",
    }


def _is_formula_text(value: Any) -> bool:
    return bool(_formula_text(value))


def _formula_text(value: Any) -> str:
    if isinstance(value, str) and value.startswith("="):
        return value
    text = getattr(value, "text", None)
    if isinstance(text, str) and text.startswith("="):
        return text
    return ""


def _has_nonblank_value(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return value != ""
    return True


def _raw_casefold_label_map(wb: Any, *, max_cells: int = 20000) -> dict[str, set[str]]:
    labels: dict[str, set[str]] = {}
    scanned = 0
    for ws in wb.worksheets:
        for row in ws.iter_rows():
            for cell in row:
                scanned += 1
                if scanned > max_cells:
                    return labels
                value = cell.value
                if _is_formula_text(value) or not isinstance(value, str):
                    continue
                text = value.strip()
                if not text or len(text) > 80 or "\n" in text or not re.search(r"[A-Za-z]", text):
                    continue
                labels.setdefault(text.casefold(), set()).add(text)
    return labels


def _task_mentions_formula(task_lower: str) -> bool:
    return any(token in task_lower for token in ("formula", "formulas", "recalc", "calculate", "computed"))


def _task_requests_formula_output(task_lower: str) -> bool:
    return any(
        token in task_lower
        for token in (
            "formula",
            "formulas",
            "corrected formula",
            "fix the formula",
            "modify the formula",
            "write formulas",
            "enter formulas",
            "fill formulas",
            "formula in",
            "formula into",
            "what formula",
            "which formula",
            "formula to",
            "how can i retrieve",
            "how do i retrieve",
            "how can i compare",
            "how do i compare",
            "how can i match",
            "how do i match",
            "index/match",
            "index match",
            "vlookup",
            "xlookup",
            "sumproduct",
            "sumif",
            "sumifs",
            "countif",
            "countifs",
            "workday",
            "networkdays",
        )
    )


def _task_requests_static_values(task_lower: str) -> bool:
    return any(
        token in task_lower
        for token in (
            "static value",
            "static values",
            "hardcode",
            "hard-code",
            "paste values",
            "values only",
            "not formulas",
            "without formulas",
        )
    )


def _task_allows_non_formula_route(task_lower: str) -> bool:
    return any(
        token in task_lower
        for token in (
            "formula or shortcut",
            "formula/shortcut",
            "formula or vba",
            "formula or macro",
            "formula or alternative",
            "formula or another method",
            "formula or any other method",
            "vba or alternative",
            "macro or alternative",
            "using vba or alternative",
            "shortcut to convert",
            "shortcut",
        )
    )


def _task_allows_formula_guard_drop(task_lower: str) -> bool:
    return any(
        token in task_lower
        for token in (
            "include blanks",
            "include blank",
            "remove blank guard",
            "remove the blank guard",
            "treat blanks as zero",
            "treat blank as zero",
        )
    )


def _task_mentions_header_label_binding(task_lower: str) -> bool:
    if any(token in task_lower for token in ("return the header", "return header", "header text", "header name")):
        return True
    if "label" in task_lower and any(token in task_lower for token in ("column", "header", "return", "populate")):
        return True
    return "column" in task_lower and any(
        token in task_lower
        for token in (
            "which column",
            "corresponding",
            "return",
            "retrieve",
            "populate",
            "contains numeric",
            "contains a numeric",
        )
    )


def _task_requests_case_normalization(task_lower: str) -> bool:
    return any(
        token in task_lower
        for token in (
            "uppercase",
            "upper case",
            "lowercase",
            "lower case",
            "title case",
            "proper case",
            "capitalize",
            "capitalise",
            "case-insensitive",
            "case insensitive",
        )
    )


def _task_allows_formula_errors(task_lower: str) -> bool:
    return any(
        token in task_lower
        for token in (
            "show formula errors",
            "return #",
            "display #",
            "#n/a error",
            "#n/a error value",
            "contain the #n/a",
            "contains the #n/a",
            "not the #n/a",
            "iserror",
        )
    )


def _task_mentions_date(task_lower: str) -> bool:
    return any(
        token in task_lower
        for token in (
            "date",
            "dates",
            "day",
            "days",
            "month",
            "year",
            "week",
            "workday",
            "time",
            "timestamp",
        )
    )


def _task_requests_text_dates(task_lower: str) -> bool:
    return any(
        token in task_lower
        for token in (
            "date text",
            "dates as text",
            "as text",
            "text date",
            "string date",
            "date string",
        )
    )


def _task_mentions_blank(task_lower: str) -> bool:
    return any(token in task_lower for token in ("blank", "empty", "clear", "no value", "null"))


def _task_mentions_numeric_display(task_lower: str) -> bool:
    display_terms = ("display", "show", "format", "formatted", "number format", "accounting", "currency")
    numeric_terms = (
        "zero",
        "zeros",
        "blank",
        "empty",
        "hyphen",
        "dash",
        "negative",
        "red",
        "numeric",
        "number",
        "amount",
        "balance",
        "total",
        "sum",
    )
    return any(term in task_lower for term in display_terms) and any(
        term in task_lower for term in numeric_terms
    )


def _looks_like_date_text(value: str) -> bool:
    text = value.strip()
    if not text:
        return False
    return bool(
        re.fullmatch(r"\d{4}[-/]\d{1,2}[-/]\d{1,2}(?:[ T]\d{1,2}:\d{2}(?::\d{2})?)?", text)
        or re.fullmatch(r"\d{1,2}[-/]\d{1,2}[-/]\d{2,4}(?:[ T]\d{1,2}:\d{2}(?::\d{2})?)?", text)
        or re.fullmatch(r"\d{1,2}-[A-Za-z]{3}-\d{2,4}", text)
    )


def _is_date_number_format(number_format: str) -> bool:
    fmt = number_format.lower()
    if not fmt or fmt == "general":
        return False
    # Strip quoted literals so normal words do not look like date tokens.
    fmt = re.sub(r'"[^"]*"', "", fmt)
    return bool(re.search(r"(^|[^a-z])([dmyh]{1,4}|mmm|mmmm|am/pm)([^a-z]|$)", fmt))


def _is_numeric_number_format(number_format: str) -> bool:
    fmt = (number_format or "").lower()
    if not fmt or fmt == "general" or fmt == "@":
        return False
    if _is_date_number_format(fmt):
        return False
    return any(token in fmt for token in ("0", "#", "?", "$", "%"))


def _cell_has_numeric_display_context(raw_cell: Any, out_cell: Any, task_lower: str) -> bool:
    raw_value = raw_cell.value
    if isinstance(raw_value, (int, float)) and not isinstance(raw_value, bool):
        return True
    if _is_numeric_number_format(str(raw_cell.number_format or "")):
        return True
    if _is_numeric_number_format(str(out_cell.number_format or "")):
        return True
    return any(
        token in task_lower
        for token in (
            "numeric",
            "number",
            "amount",
            "balance",
            "total",
            "sum",
            "accounting",
            "currency",
            "zero",
            "zeros",
        )
    )


def _formula_has_blank_guard(formula: str) -> bool:
    compact = re.sub(r"\s+", "", formula.upper())
    return bool(
        re.search(r"IF\([^,]*(?:=\"\"|<>\"\")", compact)
        or re.search(r"IF\([^,]*,[^,]*\"\"", compact)
        or "ISBLANK(" in compact
        or '=""' in compact
        or '<>""' in compact
    )


def _formula_unresolved_placeholder_issue(formula: str) -> str:
    if re.search(r"\{[A-Za-z_][A-Za-z0-9_ .:+\-*/]{0,80}\}", formula):
        return "Target formula contains a Python/template-style `{...}` placeholder."
    return ""


def _formula_malformed_if_issue(formula: str) -> str:
    compact = re.sub(r"\s+", "", formula.upper())
    if "IF(" in compact and ",," in compact:
        return "Target formula contains an IF branch with an omitted argument, which is usually an accidental blank branch."
    return ""


def _formula_criteria_range_expression_issue(formula: str) -> str:
    upper = formula.upper()
    if not any(fn in upper for fn in ("SUMIFS(", "COUNTIFS(", "AVERAGEIFS(")):
        return ""
    column_range = r"\$?[A-Z]{1,3}:\$?[A-Z]{1,3}"
    cell_range = r"\$?[A-Z]{1,3}\$?\d+:\$?[A-Z]{1,3}\$?\d+"
    if re.search(rf"(?:{column_range}|{cell_range})\s*[+\-*/]\s*(?:{column_range}|{cell_range})", formula):
        return "Target formula uses arithmetic between ranges inside an *IFS criteria-range argument."
    return ""


def _formula_time_wrap_issue(formula: str, task_lower: str) -> str:
    if not any(
        token in task_lower
        for token in (
            "midnight",
            "cross midnight",
            "crossover",
            "cross-over",
            "next day",
            "previous day",
            "cut off",
            "cutoff",
        )
    ):
        return ""
    compact = re.sub(r"\s+", "", formula.upper())
    if "MOD(" in compact:
        return ""
    if "TIME(" in compact and re.search(r"[A-Z]{1,3}\d+-TIME\(", compact):
        return "Target time formula subtracts a TIME value without wrapping clock-time results across midnight."
    return ""


def _index_match_dimensionality_issue(formula: str) -> str:
    text = formula.replace(" ", "")
    if "INDEX(" not in text.upper() or "MATCH(" not in text.upper():
        return ""
    for match in re.finditer(
        r"INDEX\((?P<range>\$?[A-Z]{1,3}\$?\d+:\$?[A-Z]{1,3}\$?\d+),0,MATCH\(",
        text,
        flags=re.IGNORECASE,
    ):
        a1_range = match.group("range").replace("$", "")
        try:
            min_col, _, max_col, _ = range_boundaries(a1_range)
        except ValueError:
            continue
        if max_col - min_col + 1 <= 1:
            return (
                "INDEX uses row_num=0 and a MATCH-derived column index, but the indexed range is only one column wide."
            )
    return ""
