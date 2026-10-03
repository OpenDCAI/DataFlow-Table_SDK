"""Transactional validation and cell-level commit for workbook candidates."""

from __future__ import annotations

import copy
import hashlib
import math
import os
import posixpath
import re
import uuid
import zipfile
from collections import Counter
from itertools import zip_longest
from pathlib import Path
from typing import Any, Iterable
from xml.etree import ElementTree

from openpyxl import load_workbook
from openpyxl.cell.cell import MergedCell
from openpyxl.utils import column_index_from_string, get_column_letter, range_boundaries
from openpyxl.utils.cell import coordinate_to_tuple

from .workbook_mutation_evidence import review_workbook_mutation_evidence
from .workbook_semantic_compiler import (
    WorkbookSemanticContract,
    instruction_requests_conditional_formatting,
)
from .workbook_streaming import StreamCell, StreamingWorkbook, is_large_workbook_package


_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PACKAGE_REL = "http://schemas.openxmlformats.org/package/2006/relationships"
_XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"
_CELL_RE = re.compile(r"^([A-Z]+)([1-9][0-9]*)$")
_PLACEHOLDER_TEXT = frozenset({"", "-", "--", "n/a", "na", "nm", "tbd", "none", "null"})
_TEXT_REWRITE_WORDS = re.compile(
    r"\b(?:rename|relabel|replace\s+(?:the\s+)?(?:label|header)|"
    r"change\s+(?:the\s+)?(?:label|header)|naming convention)\b",
    re.IGNORECASE,
)
_FORMULA_ERRORS = ("#REF!", "#DIV/0!", "#VALUE!", "#NAME?", "#N/A", "#NUM!")
_MAX_REPORTED_CELLS = 200
_MAX_TRANSACTION_ACTIONS = 256


def validate_workbook_transaction(
    *,
    public_input: Path,
    candidate: Path,
    instruction: str,
    contract: WorkbookSemanticContract,
) -> dict[str, Any]:
    """Validate a candidate without mutating either workbook.

    Hard violations are limited to independently provable preservation or
    formula-integrity failures.  Unexplained changes outside an inferred write
    set remain warnings unless the public instruction supplied a binding range.
    """

    report: dict[str, Any] = {
        "schema_version": "dataflow.sdk_workbook_transaction_validation.v1",
        "source": "public_input_candidate_and_semantic_contract_only",
        "valid": True,
        "public_input": str(public_input),
        "candidate": str(candidate),
        "authorized_ranges": [f"{sheet}!{a1_range}" for sheet, a1_range in contract.authorized_ranges()],
        "hard_violations": [],
        "repairable_violations": [],
        "warnings": [],
        "safe_rollback_actions": [],
        "evidence": {},
    }
    if is_large_workbook_package(public_input) or is_large_workbook_package(candidate):
        return _validate_workbook_transaction_streaming(
            report=report,
            public_input=Path(public_input),
            candidate=Path(candidate),
            instruction=instruction,
            contract=contract,
        )
    try:
        raw = load_workbook(public_input, data_only=False, keep_links=True)
        output = load_workbook(candidate, data_only=False, keep_links=True)
    except Exception as exc:
        report["valid"] = False
        report["hard_violations"].append(
            {
                "code": "workbook_transaction_unreadable",
                "message": f"Could not open transaction workbooks: {type(exc).__name__}: {exc}",
            }
        )
        return report

    try:
        authorized = contract.authorized_ranges()
        binding_ranges = [
            (item.sheet, item.a1_range)
            for item in contract.write_set
            if item.binding
        ]
        mutation_report = _mutation_report(
            instruction=instruction,
            public_input=Path(public_input),
            candidate=Path(candidate),
            authorized=authorized,
            contract=contract,
        )
        report["evidence"]["mutation_diff"] = mutation_report
        serializer_normalized_cells = set(
            (mutation_report.get("evidence") or {}).get("serializer_normalized_cells") or []
        )
        for issue in mutation_report.get("blocking_issues") or []:
            if not isinstance(issue, dict) or not _is_structural_mutation_issue(str(issue.get("code") or "")):
                continue
            promoted = dict(issue)
            promoted.setdefault("source", "public_write_set_structure_diff")
            report["hard_violations"].append(promoted)

        raw_names = list(raw.sheetnames)
        output_names = list(output.sheetnames)
        missing = [name for name in raw_names if name not in output_names]
        new = [name for name in output_names if name not in raw_names]
        if missing:
            report["hard_violations"].append(
                {
                    "code": "workbook_transaction_existing_sheet_removed",
                    "sheets": missing,
                    "message": "The candidate removed one or more public input sheets.",
                }
            )
        shared_raw_order = [name for name in raw_names if name in output_names]
        shared_output_order = [name for name in output_names if name in raw_names]
        if shared_raw_order != shared_output_order:
            report["hard_violations"].append(
                {
                    "code": "workbook_transaction_existing_sheet_order_changed",
                    "message": "The relative order of existing sheets changed.",
                }
            )
        if new and not contract.supports("new_sheet"):
            report["hard_violations"].append(
                {
                    "code": "workbook_transaction_unrequested_sheet_added",
                    "sheets": new,
                    "message": "The candidate added sheets without a public new-sheet request.",
                }
            )
        elif contract.supports("new_sheet") and not new:
            report["repairable_violations"].append(
                {
                    "code": "workbook_transaction_requested_new_sheet_missing",
                    "message": (
                        "The grounded public intent requests a new sheet, but the "
                        "candidate added none."
                    ),
                    "repair_scope": "new_sheet_output_layout",
                }
            )

        _validate_output_layout_openpyxl(raw, output, contract, report)
        _validate_conditional_formatting_openpyxl(
            raw,
            output,
            instruction=instruction,
            contract=contract,
            report=report,
        )

        changed_cells: list[str] = []
        outside_cells: list[str] = []
        protected_label_changes: list[str] = []
        structural_spacer_changes: list[str] = []
        for sheet_name in shared_raw_order:
            raw_sheet = raw[sheet_name]
            out_sheet = output[sheet_name]
            coordinates = set(getattr(raw_sheet, "_cells", {})) | set(getattr(out_sheet, "_cells", {}))
            for row, column in sorted(coordinates):
                raw_cell = raw_sheet.cell(row=row, column=column)
                out_cell = out_sheet.cell(row=row, column=column)
                if _equivalent_cell(raw_cell, out_cell):
                    continue
                coordinate = f"{sheet_name}!{out_cell.coordinate}"
                if coordinate in serializer_normalized_cells:
                    continue
                changed_cells.append(coordinate)
                inside = _cell_in_ranges(sheet_name, row, column, authorized)
                if not inside:
                    outside_cells.append(coordinate)
                rollback_reason = _safe_rollback_reason(
                    raw_sheet,
                    raw_cell,
                    out_cell,
                    instruction=instruction,
                    inside_authorized=inside,
                )
                if rollback_reason:
                    action = {
                        "rule": rollback_reason,
                        "sheet": sheet_name,
                        "cell": out_cell.coordinate,
                        "old_value": out_cell.value,
                        "new_value": raw_cell.value,
                        "new_style_id": int(raw_cell.style_id or 0),
                        "confidence": "high",
                        "evidence": ["public_input_preservation", "candidate_diff"],
                    }
                    report["safe_rollback_actions"].append(action)
                    if rollback_reason == "restore_overwritten_text_label":
                        protected_label_changes.append(coordinate)
                    else:
                        structural_spacer_changes.append(coordinate)

            if not contract.supports("visualization"):
                raw_chart_count = len(getattr(raw_sheet, "_charts", []))
                out_chart_count = len(getattr(out_sheet, "_charts", []))
                if raw_chart_count != out_chart_count:
                    report["hard_violations"].append(
                        {
                            "code": "workbook_transaction_chart_set_changed_without_request",
                            "sheet": sheet_name,
                            "before": raw_chart_count,
                            "after": out_chart_count,
                        }
                    )

        if protected_label_changes:
            report["hard_violations"].append(
                {
                    "code": "workbook_transaction_text_label_overwritten",
                    "cells": protected_label_changes[:_MAX_REPORTED_CELLS],
                    "changed_cell_count": len(protected_label_changes),
                    "message": "Existing public text labels were overwritten outside the authorized write set.",
                }
            )
        if structural_spacer_changes:
            report["hard_violations"].append(
                {
                    "code": "workbook_transaction_structural_spacer_written",
                    "cells": structural_spacer_changes[:_MAX_REPORTED_CELLS],
                    "changed_cell_count": len(structural_spacer_changes),
                    "message": "The candidate wrote into independently identified structural spacer cells.",
                }
            )
        unexplained = [
            coordinate
            for coordinate in outside_cells
            if coordinate not in set(protected_label_changes) | set(structural_spacer_changes)
        ]
        if unexplained:
            payload = {
                "code": "workbook_transaction_cells_changed_outside_typed_write_set",
                "cells": unexplained[:_MAX_REPORTED_CELLS],
                "changed_cell_count": len(unexplained),
                "message": "Candidate cells changed outside the compiled typed write set.",
            }
            if binding_ranges:
                report["hard_violations"].append(payload)
            else:
                report["warnings"].append(payload)

        _validate_typed_targets(raw, output, contract, report)
        report["evidence"].update(
            {
                "changed_cell_count": len(changed_cells),
                "changed_cells": changed_cells[:_MAX_REPORTED_CELLS],
                "outside_typed_write_set_cell_count": len(outside_cells),
                "new_sheets": new,
                "missing_sheets": missing,
            }
        )
    finally:
        raw.close()
        output.close()

    report["safe_rollback_actions"] = report["safe_rollback_actions"][:_MAX_TRANSACTION_ACTIONS]
    report["valid"] = not report["hard_violations"]
    report["status"] = (
        "rejected" if report["hard_violations"] else "repairable" if report["repairable_violations"] else "valid"
    )
    return report


def _validate_workbook_transaction_streaming(
    *,
    report: dict[str, Any],
    public_input: Path,
    candidate: Path,
    instruction: str,
    contract: WorkbookSemanticContract,
) -> dict[str, Any]:
    """Validate multi-million-cell templates with a merge-streamed cell diff."""

    authorized = contract.authorized_ranges()
    binding_ranges = [(item.sheet, item.a1_range) for item in contract.write_set if item.binding]
    target_coordinates = _typed_target_coordinates(contract)
    target_snapshots: dict[tuple[str, str], tuple[StreamCell, StreamCell]] = {}
    changed_cells: list[str] = []
    outside_cells: list[str] = []
    changed_count = 0
    outside_count = 0
    protected_label_cells: list[str] = []
    protected_label_count = 0
    unexplained: list[str] = []
    structure_changes: list[dict[str, Any]] = []
    conditional_format_changed = False
    try:
        with StreamingWorkbook(public_input) as raw, StreamingWorkbook(candidate) as output:
            raw_names = list(raw.sheet_names)
            output_names = list(output.sheet_names)
            missing = [name for name in raw_names if name not in output_names]
            new = [name for name in output_names if name not in raw_names]
            if missing:
                report["hard_violations"].append(
                    {
                        "code": "workbook_transaction_existing_sheet_removed",
                        "sheets": missing,
                        "message": "The candidate removed one or more public input sheets.",
                    }
                )
            shared_raw_order = [name for name in raw_names if name in output_names]
            shared_output_order = [name for name in output_names if name in raw_names]
            if shared_raw_order != shared_output_order:
                report["hard_violations"].append(
                    {
                        "code": "workbook_transaction_existing_sheet_order_changed",
                        "message": "The relative order of existing sheets changed.",
                    }
                )
            if new and not contract.supports("new_sheet"):
                report["hard_violations"].append(
                    {
                        "code": "workbook_transaction_unrequested_sheet_added",
                        "sheets": new,
                    }
                )
            elif contract.supports("new_sheet") and not new:
                report["repairable_violations"].append(
                    {
                        "code": "workbook_transaction_requested_new_sheet_missing",
                        "message": (
                            "The grounded public intent requests a new sheet, but "
                            "the candidate added none."
                        ),
                        "repair_scope": "new_sheet_output_layout",
                    }
                )
            raw_structure = raw.workbook_structure_signature()
            output_structure = output.workbook_structure_signature()
            if raw_structure.get("defined_names") != output_structure.get("defined_names"):
                report["hard_violations"].append(
                    {
                        "code": "workbook_defined_names_changed_outside_public_write_set",
                        "message": "Defined names changed in a streaming large-workbook transaction.",
                    }
                )
            chart_count_changed = (
                raw_structure.get("chart_part_count") != output_structure.get("chart_part_count")
            )
            chart_content_changed = (
                raw_structure.get("chart_signatures") != output_structure.get("chart_signatures")
            )
            if not contract.supports("visualization") and chart_count_changed:
                report["hard_violations"].append(
                    {
                        "code": "workbook_transaction_chart_set_changed_without_request",
                        "before": raw_structure.get("chart_part_count"),
                        "after": output_structure.get("chart_part_count"),
                        "chart_content_changed": chart_content_changed,
                    }
                )
            elif not contract.supports("visualization") and chart_content_changed:
                report["warnings"].append(
                    {
                        "code": "workbook_transaction_chart_content_reserialized_or_changed",
                        "chart_part_count": raw_structure.get("chart_part_count"),
                        "message": (
                            "Chart XML content differs while the chart-part count is stable; "
                            "OOXML reserialization cannot prove a semantic chart mutation."
                        ),
                    }
                )

            for sheet_name in shared_raw_order:
                raw_sheet_structure = raw.sheet_structure_signature(sheet_name)
                output_sheet_structure = output.sheet_structure_signature(sheet_name)
                for facet in (
                    "merged_ranges",
                    "row_dimensions",
                    "column_dimensions",
                    "table_signatures",
                    "data_validations",
                    "conditional_formats",
                ):
                    if raw_sheet_structure.get(facet) == output_sheet_structure.get(facet):
                        continue
                    if facet == "conditional_formats" and instruction_requests_conditional_formatting(
                        instruction
                    ):
                        conditional_format_changed = True
                        structure_changes.append(
                            {
                                "code": "workbook_transaction_conditional_formats_changed",
                                "sheet": sheet_name,
                                "facet": facet,
                                "authorized_by": "public_dynamic_conditional_formatting_contract",
                            }
                        )
                        continue
                    issue = {
                        "code": f"workbook_transaction_{facet}_changed",
                        "sheet": sheet_name,
                        "facet": facet,
                        "message": (
                            "A large-workbook structural facet changed outside a "
                            "publicly authorized structural mutation."
                        ),
                    }
                    structure_changes.append(issue)
                    if authorized:
                        report["hard_violations"].append(issue)
                    else:
                        report["warnings"].append(issue)
                for raw_cell, out_cell in _merge_stream_cells(
                    raw.iter_cells(sheet_name),
                    output.iter_cells(sheet_name),
                ):
                    coordinate = raw_cell.coordinate if raw_cell is not None else out_cell.coordinate
                    row = raw_cell.row if raw_cell is not None else out_cell.row
                    column = raw_cell.column if raw_cell is not None else out_cell.column
                    raw_value = raw_cell or _blank_stream_cell(row, column)
                    out_value = out_cell or _blank_stream_cell(row, column)
                    key = (sheet_name, coordinate)
                    if key in target_coordinates:
                        target_snapshots[key] = (raw_value, out_value)
                    if _equivalent_stream_cell(raw_value, out_value):
                        continue
                    changed_count += 1
                    if len(changed_cells) < _MAX_REPORTED_CELLS:
                        changed_cells.append(f"{sheet_name}!{coordinate}")
                    inside = _cell_in_ranges(sheet_name, row, column, authorized)
                    if not inside:
                        outside_count += 1
                        if len(outside_cells) < _MAX_REPORTED_CELLS:
                            outside_cells.append(f"{sheet_name}!{coordinate}")
                    if (
                        not inside
                        and raw_value.formula is None
                        and isinstance(raw_value.value, str)
                        and _normalize(raw_value.value) not in _PLACEHOLDER_TEXT
                        and raw_value.value != out_value.value
                        and not _TEXT_REWRITE_WORDS.search(instruction or "")
                    ):
                        protected_label_count += 1
                        if len(protected_label_cells) < _MAX_REPORTED_CELLS:
                            protected_label_cells.append(f"{sheet_name}!{coordinate}")
                        if len(report["safe_rollback_actions"]) < _MAX_TRANSACTION_ACTIONS:
                            report["safe_rollback_actions"].append(
                                {
                                    "rule": "restore_overwritten_text_label",
                                    "sheet": sheet_name,
                                    "cell": coordinate,
                                    "old_value": out_value.semantic_value,
                                    "new_value": raw_value.value,
                                    "new_style_id": raw_value.style_id,
                                    "confidence": "high",
                                    "evidence": ["public_input_preservation", "streaming_candidate_diff"],
                                }
                            )
                    elif not inside and len(unexplained) < _MAX_REPORTED_CELLS:
                        unexplained.append(f"{sheet_name}!{coordinate}")

            if protected_label_count:
                report["hard_violations"].append(
                    {
                        "code": "workbook_transaction_text_label_overwritten",
                        "cells": protected_label_cells,
                        "changed_cell_count": protected_label_count,
                    }
                )
            unexplained_count = max(0, outside_count - protected_label_count)
            if unexplained_count:
                payload = {
                    "code": "workbook_transaction_cells_changed_outside_typed_write_set",
                    "cells": unexplained,
                    "changed_cell_count": unexplained_count,
                    "message": "Candidate cells changed outside the compiled typed write set.",
                }
                if binding_ranges:
                    report["hard_violations"].append(payload)
                else:
                    report["warnings"].append(payload)
            report["warnings"].append(
                {
                    "code": "workbook_transaction_streaming_large_workbook_scan",
                    "message": "Cell values, formulas, styles, sheet order, names, and chart parts were validated with bounded OOXML streaming.",
                }
            )
            dynamic_conditional_formatting_valid = _validate_conditional_formatting_streaming(
                raw,
                output,
                instruction=instruction,
                contract=contract,
                report=report,
            )
            _validate_streaming_targets(
                contract,
                target_coordinates,
                target_snapshots,
                report,
                output,
                raw_workbook=raw,
                dynamic_conditional_formatting_valid=dynamic_conditional_formatting_valid,
            )
            _validate_streaming_output_layout(
                raw,
                output,
                new_sheets=new,
                contract=contract,
                report=report,
            )
            report["evidence"].update({
                "streaming_large_workbook": True,
                "raw_worksheet_xml_bytes": raw.worksheet_xml_bytes,
                "output_worksheet_xml_bytes": output.worksheet_xml_bytes,
                "changed_cell_count": changed_count,
                "changed_cells": changed_cells,
                "outside_typed_write_set_cell_count": outside_count,
                "outside_typed_write_set_cells": outside_cells,
                "new_sheets": new,
                "missing_sheets": missing,
                "structure_changes": structure_changes,
                "mutation_diff": {
                    "schema_version": "dataflow.sdk_workbook_mutation_evidence.v1",
                    "source": "streaming_ooxml_cell_diff",
                    "applies": True,
                    "valid": not binding_ranges or outside_count == 0,
                    "inside_write_set_cell_change_count": max(0, changed_count - outside_count),
                    "outside_write_set_cell_change_count": outside_count,
                },
            })
    except Exception as exc:
        report["hard_violations"].append(
            {
                "code": "workbook_transaction_streaming_unreadable",
                "message": f"{type(exc).__name__}: {exc}",
            }
        )
    report["valid"] = not report["hard_violations"]
    report["status"] = (
        "rejected" if report["hard_violations"] else "repairable" if report["repairable_violations"] else "valid"
    )
    return report


def _validate_conditional_formatting_openpyxl(
    raw: Any,
    output: Any,
    *,
    instruction: str,
    contract: WorkbookSemanticContract,
    report: dict[str, Any],
) -> None:
    formatting = contract.formatting_contract or {}
    if (
        formatting.get("mode") != "dynamic_conditional_formatting"
        or not instruction_requests_conditional_formatting(instruction)
    ):
        return
    raw_rules = _conditional_rule_records(raw)
    output_rules = _conditional_rule_records(output)
    added_or_changed = [
        output_rules[key]
        for key in sorted(set(output_rules) - set(raw_rules))
    ]
    target_sheet = str(formatting.get("target_sheet") or "")
    target_range = str(formatting.get("target_range") or "")
    targeted = [
        item
        for item in added_or_changed
        if not target_sheet
        or not target_range
        or (
            item["sheet"] == target_sheet
            and any(_a1_ranges_overlap(a1_range, target_range) for a1_range in item["ranges"])
        )
    ]
    semantic_matches = [
        item
        for item in targeted
        if _conditional_rule_matches_kind(item, str(formatting.get("condition_kind") or ""))
    ]
    if semantic_matches:
        report["evidence"]["dynamic_conditional_formatting"] = {
            "valid": True,
            "added_or_changed_rule_count": len(added_or_changed),
            "targeted_rule_count": len(targeted),
            "semantic_match_count": len(semantic_matches),
            "target_sheet": target_sheet,
            "target_range": target_range,
            "rules": [item["fingerprint"] for item in semantic_matches[:16]],
        }
        return
    report["repairable_violations"].append(
        {
            "code": "workbook_transaction_conditional_formatting_rule_missing",
            "message": (
                "The public task requires value-dependent formatting, but the "
                "candidate added or changed no Excel conditional-format rule. "
                "A one-time static fill does not preserve the requested condition."
            ),
            "repair_scope": "dynamic_conditional_formatting",
            "public_condition": formatting.get("public_condition_excerpt"),
            "target_sheet": target_sheet,
            "target_range": target_range,
            "added_rule_count": len(added_or_changed),
            "targeted_rule_count": len(targeted),
        }
    )


def _validate_conditional_formatting_streaming(
    raw: StreamingWorkbook,
    output: StreamingWorkbook,
    *,
    instruction: str,
    contract: WorkbookSemanticContract,
    report: dict[str, Any],
) -> bool:
    formatting = contract.formatting_contract or {}
    if (
        formatting.get("mode") != "dynamic_conditional_formatting"
        or not instruction_requests_conditional_formatting(instruction)
    ):
        return False
    raw_rules: dict[str, dict[str, Any]] = {}
    output_rules: dict[str, dict[str, Any]] = {}
    for sheet_name in raw.sheet_names:
        raw_rules.update(raw.conditional_format_records(sheet_name))
    for sheet_name in output.sheet_names:
        output_rules.update(output.conditional_format_records(sheet_name))
    added_or_changed = [
        output_rules[key]
        for key in sorted(set(output_rules) - set(raw_rules))
    ]
    target_sheet = str(formatting.get("target_sheet") or "")
    target_range = str(formatting.get("target_range") or "")
    targeted = [
        item
        for item in added_or_changed
        if not target_sheet
        or not target_range
        or (
            item["sheet"] == target_sheet
            and any(_a1_ranges_overlap(a1_range, target_range) for a1_range in item["ranges"])
        )
    ]
    semantic_matches = [
        item
        for item in targeted
        if _conditional_rule_matches_kind(item, str(formatting.get("condition_kind") or ""))
    ]
    if semantic_matches:
        report["evidence"]["dynamic_conditional_formatting"] = {
            "valid": True,
            "streaming_large_workbook": True,
            "added_or_changed_rule_count": len(added_or_changed),
            "targeted_rule_count": len(targeted),
            "semantic_match_count": len(semantic_matches),
            "target_sheet": target_sheet,
            "target_range": target_range,
            "rules": [item["fingerprint"] for item in semantic_matches[:16]],
        }
        return True
    report["repairable_violations"].append(
        {
            "code": "workbook_transaction_conditional_formatting_rule_missing",
            "message": (
                "The public task requires value-dependent formatting, but the candidate "
                "added or changed no semantically matching Excel conditional-format rule."
            ),
            "repair_scope": "dynamic_conditional_formatting",
            "public_condition": formatting.get("public_condition_excerpt"),
            "target_sheet": target_sheet,
            "target_range": target_range,
            "added_rule_count": len(added_or_changed),
            "targeted_rule_count": len(targeted),
            "streaming_large_workbook": True,
        }
    )
    return False


def _conditional_rule_fingerprints(workbook: Any) -> set[str]:
    return set(_conditional_rule_records(workbook))


def _conditional_rule_records(workbook: Any) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for worksheet in workbook.worksheets:
        for item in worksheet.conditional_formatting:
            ranges = [part for part in str(getattr(item, "sqref", "")).split() if part]
            for rule in getattr(item, "rules", []) or []:
                signature = (
                    worksheet.title,
                    " ".join(ranges),
                    getattr(rule, "type", None),
                    getattr(rule, "operator", None),
                    tuple(getattr(rule, "formula", None) or ()),
                    getattr(rule, "aboveAverage", None),
                    getattr(rule, "percent", None),
                    getattr(rule, "rank", None),
                    getattr(rule, "dxfId", None),
                    str(getattr(rule, "dxf", None)),
                )
                fingerprint = repr(signature)
                result[fingerprint] = {
                    "fingerprint": fingerprint,
                    "sheet": worksheet.title,
                    "ranges": ranges,
                    "type": str(getattr(rule, "type", None) or ""),
                    "operator": str(getattr(rule, "operator", None) or ""),
                    "formula": [str(value) for value in getattr(rule, "formula", None) or ()],
                    "above_average": getattr(rule, "aboveAverage", None),
                }
    return result


def _conditional_rule_matches_kind(rule: dict[str, Any], condition_kind: str) -> bool:
    if condition_kind not in {"above_average", "below_average"}:
        return True
    rule_type = str(rule.get("type") or "").casefold()
    formulas = " ".join(str(item) for item in rule.get("formula") or []).casefold()
    if rule_type == "aboveaverage":
        above = rule.get("above_average")
        return (above is not False) if condition_kind == "above_average" else above is False
    if rule_type == "expression" and "average(" in formulas:
        return ">" in formulas if condition_kind == "above_average" else "<" in formulas
    return False


def _a1_ranges_overlap(left: str, right: str) -> bool:
    try:
        left_min_col, left_min_row, left_max_col, left_max_row = range_boundaries(left.replace("$", ""))
        right_min_col, right_min_row, right_max_col, right_max_row = range_boundaries(right.replace("$", ""))
    except ValueError:
        return False
    return not (
        left_max_col < right_min_col
        or right_max_col < left_min_col
        or left_max_row < right_min_row
        or right_max_row < left_min_row
    )


def _validate_output_layout_openpyxl(
    raw: Any,
    output: Any,
    contract: WorkbookSemanticContract,
    report: dict[str, Any],
) -> None:
    layout = contract.output_layout_contract or {}
    if layout.get("mode") == "existing_table_row_reorder":
        _validate_row_reorder_openpyxl(raw, output, layout=layout, report=report)
        return
    if layout.get("mode") == "existing_table_append_derived_column":
        _validate_derived_column_openpyxl(raw, output, layout=layout, report=report)
        return
    if layout.get("mode") != "new_sheet_explicit_column_projection":
        return
    raw_names = set(raw.sheetnames)
    new_sheets = [name for name in output.sheetnames if name not in raw_names]
    if len(new_sheets) != 1:
        report["repairable_violations"].append(
            {
                "code": "workbook_transaction_projected_new_sheet_ambiguous",
                "message": (
                    "The public projection contract requires exactly one new output "
                    f"sheet, but the candidate created {len(new_sheets)}."
                ),
                "repair_scope": "new_sheet_output_layout",
            }
        )
        return
    worksheet = output[new_sheets[0]]
    expected_headers = list(layout.get("source_headers") or [])
    width = int(layout.get("output_column_count") or len(expected_headers) or 0)
    header_positions = _header_sequence_positions_openpyxl(
        worksheet,
        expected_headers,
    )
    if len(header_positions) != 1:
        report["repairable_violations"].append(
            {
                "code": "workbook_transaction_projected_headers_mismatch",
                "message": (
                    "The new sheet does not contain one unambiguous copy of the "
                    "explicitly selected source headers in their public order."
                ),
                "repair_scope": "new_sheet_output_projection",
                "expected_headers": expected_headers,
                "candidate_header_positions": [
                    f"{get_column_letter(column)}{row}"
                    for row, column in header_positions[:8]
                ],
            }
        )
        return
    output_start_row, output_start_column = header_positions[0]
    observed_headers = [
        worksheet.cell(
            row=output_start_row,
            column=output_start_column + offset,
        ).value
        for offset in range(width)
    ]
    report["evidence"]["new_sheet_projection_location"] = {
        "header_start_cell": (
            f"{get_column_letter(output_start_column)}{output_start_row}"
        ),
        "position_was_publicly_bound": bool(layout.get("output_start_binding")),
    }
    populated = [
        cell
        for cell in getattr(worksheet, "_cells", {}).values()
        if getattr(cell, "value", None) not in (None, "")
    ]
    expected_start = str(layout.get("output_start_cell") or "")
    if (
        layout.get("output_start_binding")
        and expected_start
        and f"{get_column_letter(output_start_column)}{output_start_row}" != expected_start
    ):
        report["repairable_violations"].append(
            {
                "code": "workbook_transaction_projected_table_wrong_public_start",
                "message": "The projected table does not start at its public target cell.",
                "expected_start_cell": expected_start,
                "repair_scope": "new_sheet_output_layout",
            }
        )
    output_columns = set(
        range(output_start_column, output_start_column + width)
    )
    projection_rows = {
        cell.row for cell in populated if cell.column in output_columns
    }
    extra = [
        cell.coordinate
        for cell in populated
        if cell.row in projection_rows and cell.column not in output_columns
    ]
    if layout.get("include_only_selected_source_columns") and extra:
        report["repairable_violations"].append(
            {
                "code": "workbook_transaction_unrequested_projection_columns",
                "message": (
                    "The new sheet contains columns outside the explicitly selected "
                    "public source-column span."
                ),
                "repair_scope": "new_sheet_output_projection",
                "cells": extra[:_MAX_REPORTED_CELLS],
                "changed_cell_count": len(extra),
            }
        )
    source_sheet_name = str(layout.get("source_sheet") or "")
    source_columns = [str(value) for value in layout.get("source_columns") or []]
    source_header_row = int(layout.get("source_header_row") or 1)
    if layout.get("preserve_source_values") and source_sheet_name in raw.sheetnames and source_columns:
        source_sheet = raw[source_sheet_name]
        source_indexes = []
        for value in source_columns:
            try:
                source_indexes.append(range_boundaries(f"{value}1")[0])
            except ValueError:
                source_indexes = []
                break
        populated_rows = [
            row
            for row in range(source_header_row, int(source_sheet.max_row or source_header_row) + 1)
            if any(source_sheet.cell(row=row, column=column).value not in (None, "") for column in source_indexes)
        ]
        source_last_row = max(populated_rows, default=source_header_row)
        mismatches: list[dict[str, Any]] = []
        for source_row in range(source_header_row, source_last_row + 1):
            output_row = output_start_row + source_row - source_header_row
            for output_column, source_column in enumerate(source_indexes, start=1):
                expected = source_sheet.cell(row=source_row, column=source_column).value
                observed = worksheet.cell(
                    row=output_row,
                    column=output_start_column + output_column - 1,
                ).value
                if expected == observed:
                    continue
                mismatches.append(
                    {
                        "source_cell": f"{source_sheet_name}!{get_column_letter(source_column)}{source_row}",
                        "output_cell": (
                            f"{worksheet.title}!"
                            f"{get_column_letter(output_start_column + output_column - 1)}"
                            f"{output_row}"
                        ),
                        "expected": expected,
                        "observed": observed,
                    }
                )
                if len(mismatches) >= _MAX_REPORTED_CELLS:
                    break
            if len(mismatches) >= _MAX_REPORTED_CELLS:
                break
        expected_output_rows = max(1, source_last_row - source_header_row + 1)
        last_output_row = output_start_row + expected_output_rows - 1
        extra_rows = sorted(
            {
                cell.row
                for cell in populated
                if cell.column in output_columns and cell.row > last_output_row
            }
        )
        report["evidence"]["new_sheet_projection_content"] = {
            "valid": not mismatches and not extra_rows,
            "source_sheet": source_sheet_name,
            "source_columns": source_columns,
            "expected_output_row_count": expected_output_rows,
            "mismatch_count": len(mismatches),
            "extra_output_rows": extra_rows[:_MAX_REPORTED_CELLS],
        }
        if mismatches or extra_rows:
            report["repairable_violations"].append(
                {
                    "code": "workbook_transaction_projected_content_mismatch",
                    "message": "The new sheet does not exactly project the publicly selected source columns.",
                    "mismatches": mismatches,
                    "extra_output_rows": extra_rows[:_MAX_REPORTED_CELLS],
                    "repair_scope": "new_sheet_output_projection",
                }
            )


def _header_sequence_positions_openpyxl(
    worksheet: Any,
    expected_headers: list[Any],
) -> list[tuple[int, int]]:
    if not expected_headers:
        return []
    anchor_offset = next(
        (
            index
            for index, value in enumerate(expected_headers)
            if value not in (None, "")
        ),
        None,
    )
    if anchor_offset is None:
        return []
    anchor_value = expected_headers[anchor_offset]
    positions: set[tuple[int, int]] = set()
    for cell in getattr(worksheet, "_cells", {}).values():
        if cell.value != anchor_value:
            continue
        start_column = int(cell.column) - anchor_offset
        if start_column < 1:
            continue
        observed = [
            worksheet.cell(row=int(cell.row), column=start_column + offset).value
            for offset in range(len(expected_headers))
        ]
        if observed == expected_headers:
            positions.add((int(cell.row), start_column))
    return sorted(positions)[:9]


def _validate_derived_column_openpyxl(
    raw: Any,
    output: Any,
    *,
    layout: dict[str, Any],
    report: dict[str, Any],
) -> None:
    sheet_name = str(layout.get("source_sheet") or "")
    target_column = str(layout.get("target_column") or "").upper()
    target_header = layout.get("target_header")
    header_row = int(layout.get("source_header_row") or 1)
    data_start_row = int(layout.get("data_start_row") or header_row + 1)
    data_end_row = int(layout.get("data_end_row") or header_row)
    if sheet_name not in raw.sheetnames or sheet_name not in output.sheetnames or not target_column:
        report["hard_violations"].append(
            {
                "code": "workbook_transaction_derived_column_contract_unbound",
                "sheet": sheet_name,
                "target_column": target_column,
            }
        )
        return
    worksheet = output[sheet_name]
    source_worksheet = raw[sheet_name]
    observed_header = worksheet[f"{target_column}{header_row}"].value
    if observed_header != target_header:
        report["repairable_violations"].append(
            {
                "code": "workbook_transaction_derived_column_header_mismatch",
                "cell": f"{sheet_name}!{target_column}{header_row}",
                "expected_header": target_header,
                "observed_header": observed_header,
            }
        )
    derivation = layout.get("row_derivation") if isinstance(layout.get("row_derivation"), dict) else {}
    formula_template = str(derivation.get("formula_template") or "")
    blank_cells: list[str] = []
    formula_mismatches: list[dict[str, Any]] = []
    for row in range(data_start_row, data_end_row + 1):
        coordinate = f"{target_column}{row}"
        value = worksheet[coordinate].value
        if value in (None, ""):
            blank_cells.append(f"{sheet_name}!{coordinate}")
            continue
        if not formula_template:
            continue
        expected_formula = formula_template.format(row=row)
        if _formula_key(value) == _formula_key(expected_formula):
            continue
        literal_match, expected_value = _derived_literal_matches_openpyxl(
            source_worksheet,
            row=row,
            observed=value,
            derivation=derivation,
        )
        if not literal_match:
            formula_mismatches.append(
                {
                    "cell": f"{sheet_name}!{coordinate}",
                    "expected_formula": expected_formula,
                    "expected_value": expected_value,
                    "observed_value": value,
                }
            )
    report["evidence"]["derived_column_contract"] = {
        "valid": observed_header == target_header and not blank_cells and not formula_mismatches,
        "sheet": sheet_name,
        "target_column": target_column,
        "target_header": target_header,
        "data_row_count": max(0, data_end_row - data_start_row + 1),
        "blank_cell_count": len(blank_cells),
        "formula_mismatch_count": len(formula_mismatches),
    }
    if blank_cells:
        report["repairable_violations"].append(
            {
                "code": "workbook_transaction_derived_column_incomplete",
                "cells": blank_cells[:_MAX_REPORTED_CELLS],
                "changed_cell_count": len(blank_cells),
            }
        )
    if formula_mismatches:
        report["repairable_violations"].append(
            {
                "code": "workbook_transaction_derived_column_formula_mismatch",
                "cells": formula_mismatches[:_MAX_REPORTED_CELLS],
                "changed_cell_count": len(formula_mismatches),
                "derivation": derivation,
            }
        )


def _validate_row_reorder_openpyxl(
    raw: Any,
    output: Any,
    *,
    layout: dict[str, Any],
    report: dict[str, Any],
) -> None:
    sheet_name = str(layout.get("source_sheet") or "")
    table_range = str(layout.get("table_range") or "")
    if sheet_name not in raw.sheetnames or sheet_name not in output.sheetnames:
        report["hard_violations"].append(
            {
                "code": "workbook_transaction_row_reorder_source_sheet_missing",
                "sheet": sheet_name,
                "message": "The table selected for public row reordering is missing.",
            }
        )
        return
    try:
        min_column, min_row, max_column, max_row = range_boundaries(table_range)
    except ValueError:
        report["hard_violations"].append(
            {
                "code": "workbook_transaction_row_reorder_contract_invalid",
                "table_range": table_range,
            }
        )
        return

    raw_sheet = raw[sheet_name]
    output_sheet = output[sheet_name]
    header_row = int(layout.get("header_row") or min_row)
    data_start_row = int(layout.get("data_start_row") or header_row + 1)
    raw_header = _openpyxl_row_content_signature(
        raw_sheet,
        row=header_row,
        min_column=min_column,
        max_column=max_column,
    )
    output_header = _openpyxl_row_content_signature(
        output_sheet,
        row=header_row,
        min_column=min_column,
        max_column=max_column,
    )
    header_preserved = raw_header == output_header
    raw_rows = Counter(
        _openpyxl_row_content_signature(
            raw_sheet,
            row=row,
            min_column=min_column,
            max_column=max_column,
        )
        for row in range(data_start_row, max_row + 1)
    )
    output_rows = Counter(
        _openpyxl_row_content_signature(
            output_sheet,
            row=row,
            min_column=min_column,
            max_column=max_column,
        )
        for row in range(data_start_row, max_row + 1)
    )
    rows_preserved = raw_rows == output_rows
    report["evidence"]["row_reorder_contract"] = {
        "valid": header_preserved and rows_preserved,
        "sheet": sheet_name,
        "table_range": table_range,
        "header_preserved": header_preserved,
        "data_row_count": max(0, max_row - data_start_row + 1),
        "data_row_multiset_preserved": rows_preserved,
    }
    if not header_preserved:
        report["hard_violations"].append(
            {
                "code": "workbook_transaction_row_reorder_header_changed",
                "sheet": sheet_name,
                "table_range": table_range,
                "message": "A row-sort transaction changed the public table header.",
            }
        )
    if not rows_preserved:
        report["hard_violations"].append(
            {
                "code": "workbook_transaction_row_reorder_changed_row_content",
                "sheet": sheet_name,
                "table_range": table_range,
                "message": (
                    "A row-sort transaction added, removed, or changed table row "
                    "content instead of only reordering complete rows."
                ),
            }
        )


def _openpyxl_row_content_signature(
    worksheet: Any,
    *,
    row: int,
    min_column: int,
    max_column: int,
) -> tuple[str, ...]:
    return tuple(
        repr((worksheet.cell(row=row, column=column).data_type, worksheet.cell(row=row, column=column).value))
        for column in range(min_column, max_column + 1)
    )


def _validate_streaming_output_layout(
    raw: StreamingWorkbook,
    output: StreamingWorkbook,
    *,
    new_sheets: list[str],
    contract: WorkbookSemanticContract,
    report: dict[str, Any],
) -> None:
    layout = contract.output_layout_contract or {}
    if layout.get("mode") == "existing_table_row_reorder":
        _validate_streaming_row_reorder(raw, output, layout=layout, report=report)
        return
    if layout.get("mode") == "existing_table_append_derived_column":
        _validate_streaming_derived_column(raw, output, layout=layout, report=report)
        return
    if layout.get("mode") != "new_sheet_explicit_column_projection":
        return
    if len(new_sheets) != 1:
        report["repairable_violations"].append(
            {
                "code": "workbook_transaction_projected_new_sheet_ambiguous",
                "message": (
                    "The public projection contract requires exactly one new output "
                    f"sheet, but the candidate created {len(new_sheets)}."
                ),
                "repair_scope": "new_sheet_output_layout",
            }
        )
        return
    width = int(layout.get("output_column_count") or 0)
    expected_headers = list(layout.get("source_headers") or [])
    header_positions = _header_sequence_positions_streaming(
        output,
        new_sheets[0],
        expected_headers,
    )
    if len(header_positions) != 1:
        report["repairable_violations"].append(
            {
                "code": "workbook_transaction_projected_headers_mismatch",
                "message": (
                    "The streaming new sheet does not contain one unambiguous "
                    "copy of the selected public headers."
                ),
                "candidate_header_positions": [
                    f"{get_column_letter(column)}{row}"
                    for row, column in header_positions[:8]
                ],
                "repair_scope": "new_sheet_output_projection",
            }
        )
        return
    output_start_row, output_start_column = header_positions[0]
    report["evidence"]["new_sheet_projection_location"] = {
        "header_start_cell": (
            f"{get_column_letter(output_start_column)}{output_start_row}"
        ),
        "position_was_publicly_bound": bool(layout.get("output_start_binding")),
        "streaming_large_workbook": True,
    }
    expected_start = str(layout.get("output_start_cell") or "")
    if (
        layout.get("output_start_binding")
        and expected_start
        and f"{get_column_letter(output_start_column)}{output_start_row}" != expected_start
    ):
        report["repairable_violations"].append(
            {
                "code": "workbook_transaction_projected_table_wrong_public_start",
                "message": "The projected table does not start at its public target cell.",
                "expected_start_cell": expected_start,
                "repair_scope": "new_sheet_output_layout",
            }
        )
    output_columns = set(
        range(output_start_column, output_start_column + width)
    )
    extra: list[str] = []
    extra_count = 0
    current_row = -1
    row_has_projection_value = False
    row_extra: list[str] = []

    def finish_row() -> None:
        nonlocal extra_count
        if not row_has_projection_value:
            return
        extra_count += len(row_extra)
        if len(extra) < _MAX_REPORTED_CELLS:
            extra.extend(row_extra[: _MAX_REPORTED_CELLS - len(extra)])

    for cell in output.iter_cells(new_sheets[0]):
        value = cell.semantic_value
        if current_row >= 0 and cell.row != current_row:
            finish_row()
            row_has_projection_value = False
            row_extra = []
        current_row = cell.row
        if value in (None, ""):
            continue
        if cell.column in output_columns:
            row_has_projection_value = True
        else:
            row_extra.append(cell.coordinate)
    finish_row()
    if layout.get("include_only_selected_source_columns") and extra_count:
        report["repairable_violations"].append(
            {
                "code": "workbook_transaction_unrequested_projection_columns",
                "message": "The new sheet contains columns outside the selected public source-column span.",
                "repair_scope": "new_sheet_output_projection",
                "cells": extra,
                "changed_cell_count": extra_count,
            }
        )
    source_sheet = str(layout.get("source_sheet") or "")
    source_column_names = [
        str(value) for value in layout.get("source_columns") or []
    ]
    if (
        layout.get("preserve_source_values")
        and source_sheet in raw.sheet_names
        and source_column_names
    ):
        try:
            source_columns = [
                column_index_from_string(value) for value in source_column_names
            ]
        except ValueError:
            source_columns = []
        source_header_row = int(layout.get("source_header_row") or 1)
        expected_rows = _streaming_selected_rows(
            raw,
            source_sheet,
            columns=source_columns,
            start_row=source_header_row,
            row_shift=output_start_row - source_header_row,
        )
        observed_rows = _streaming_selected_rows(
            output,
            new_sheets[0],
            columns=sorted(output_columns),
            start_row=output_start_row,
        )
        sentinel = object()
        mismatches: list[dict[str, Any]] = []
        mismatch_count = 0
        for expected, observed in zip_longest(
            expected_rows,
            observed_rows,
            fillvalue=sentinel,
        ):
            if expected == observed:
                continue
            mismatch_count += 1
            if len(mismatches) < _MAX_REPORTED_CELLS:
                mismatches.append(
                    {
                        "expected": None if expected is sentinel else expected,
                        "observed": None if observed is sentinel else observed,
                    }
                )
        report["evidence"]["new_sheet_projection_content"] = {
            "valid": mismatch_count == 0,
            "streaming_large_workbook": True,
            "source_sheet": source_sheet,
            "source_columns": source_column_names,
            "mismatch_count": mismatch_count,
        }
        if mismatch_count:
            report["repairable_violations"].append(
                {
                    "code": "workbook_transaction_projected_content_mismatch",
                    "message": (
                        "The streaming new sheet does not exactly project the "
                        "publicly selected source columns."
                    ),
                    "mismatches": mismatches,
                    "mismatch_count": mismatch_count,
                    "repair_scope": "new_sheet_output_projection",
                }
            )


def _header_sequence_positions_streaming(
    workbook: StreamingWorkbook,
    sheet_name: str,
    expected_headers: list[Any],
) -> list[tuple[int, int]]:
    if not expected_headers:
        return []
    anchor_offset = next(
        (
            index
            for index, value in enumerate(expected_headers)
            if value not in (None, "")
        ),
        None,
    )
    if anchor_offset is None:
        return []
    anchor_value = expected_headers[anchor_offset]
    positions: set[tuple[int, int]] = set()
    current_row = -1
    values: dict[int, Any] = {}

    def inspect_row(row: int) -> None:
        for column, value in values.items():
            if value != anchor_value:
                continue
            start_column = column - anchor_offset
            if start_column < 1:
                continue
            observed = [
                values.get(start_column + offset)
                for offset in range(len(expected_headers))
            ]
            if observed == expected_headers:
                positions.add((row, start_column))

    for cell in workbook.iter_cells(sheet_name):
        if current_row >= 0 and cell.row != current_row:
            inspect_row(current_row)
            if len(positions) > 8:
                return sorted(positions)[:9]
            values = {}
        current_row = cell.row
        values[cell.column] = cell.semantic_value
    if current_row >= 0:
        inspect_row(current_row)
    return sorted(positions)[:9]


def _streaming_selected_rows(
    workbook: StreamingWorkbook,
    sheet_name: str,
    *,
    columns: list[int],
    start_row: int,
    row_shift: int = 0,
) -> Iterable[tuple[int, tuple[Any, ...]]]:
    if not columns:
        return
    selected = set(columns)
    current_row = -1
    values: dict[int, Any] = {}

    def payload(row: int) -> tuple[int, tuple[Any, ...]] | None:
        ordered = tuple(values.get(column) for column in columns)
        if not any(value not in (None, "") for value in ordered):
            return None
        return row + row_shift, ordered

    for cell in workbook.iter_cells(sheet_name):
        if cell.row < start_row or cell.column not in selected:
            continue
        if current_row >= 0 and cell.row != current_row:
            item = payload(current_row)
            if item is not None:
                yield item
            values = {}
        current_row = cell.row
        values[cell.column] = cell.semantic_value
    if current_row >= 0:
        item = payload(current_row)
        if item is not None:
            yield item


def _validate_streaming_derived_column(
    raw: StreamingWorkbook,
    output: StreamingWorkbook,
    *,
    layout: dict[str, Any],
    report: dict[str, Any],
) -> None:
    sheet_name = str(layout.get("source_sheet") or "")
    target_column = str(layout.get("target_column") or "").upper()
    target_header = layout.get("target_header")
    header_row = int(layout.get("source_header_row") or 1)
    data_start_row = int(layout.get("data_start_row") or header_row + 1)
    data_end_row = int(layout.get("data_end_row") or header_row)
    if sheet_name not in raw.sheet_names or sheet_name not in output.sheet_names or not target_column:
        report["hard_violations"].append(
            {
                "code": "workbook_transaction_derived_column_contract_unbound",
                "sheet": sheet_name,
                "target_column": target_column,
                "streaming_large_workbook": True,
            }
        )
        return
    try:
        target_column_index = column_index_from_string(target_column)
    except ValueError:
        report["hard_violations"].append(
            {
                "code": "workbook_transaction_derived_column_contract_unbound",
                "sheet": sheet_name,
                "target_column": target_column,
                "streaming_large_workbook": True,
            }
        )
        return
    observed: dict[int, Any] = {
        cell.row: cell.semantic_value
        for cell in output.iter_cells(sheet_name)
        if cell.column == target_column_index and header_row <= cell.row <= data_end_row
    }
    observed_header = observed.get(header_row)
    if observed_header != target_header:
        report["repairable_violations"].append(
            {
                "code": "workbook_transaction_derived_column_header_mismatch",
                "cell": f"{sheet_name}!{target_column}{header_row}",
                "expected_header": target_header,
                "observed_header": observed_header,
                "streaming_large_workbook": True,
            }
        )
    derivation = layout.get("row_derivation") if isinstance(layout.get("row_derivation"), dict) else {}
    formula_template = str(derivation.get("formula_template") or "")
    derived_expected = _streaming_derived_expected_values(raw, layout)
    blank_cells: list[str] = []
    formula_mismatches: list[dict[str, Any]] = []
    for row in range(data_start_row, data_end_row + 1):
        coordinate = f"{target_column}{row}"
        value = observed.get(row)
        if value in (None, ""):
            blank_cells.append(f"{sheet_name}!{coordinate}")
            continue
        if formula_template:
            expected_formula = formula_template.format(row=row)
            literal_match = (
                not bool(derivation.get("formula_output_required"))
                and (sheet_name, row) in derived_expected
                and _numeric_semantic_match(value, derived_expected[(sheet_name, row)])
            )
            if _formula_key(value) != _formula_key(expected_formula) and not literal_match:
                formula_mismatches.append(
                    {
                        "cell": f"{sheet_name}!{coordinate}",
                        "expected_formula": expected_formula,
                        "expected_value": derived_expected.get((sheet_name, row)),
                        "observed_value": value,
                    }
                )
    report["evidence"]["derived_column_contract"] = {
        "valid": observed_header == target_header and not blank_cells and not formula_mismatches,
        "streaming_large_workbook": True,
        "sheet": sheet_name,
        "target_column": target_column,
        "target_header": target_header,
        "data_row_count": max(0, data_end_row - data_start_row + 1),
        "blank_cell_count": len(blank_cells),
        "formula_mismatch_count": len(formula_mismatches),
    }
    if blank_cells:
        report["repairable_violations"].append(
            {
                "code": "workbook_transaction_derived_column_incomplete",
                "cells": blank_cells[:_MAX_REPORTED_CELLS],
                "changed_cell_count": len(blank_cells),
                "streaming_large_workbook": True,
            }
        )
    if formula_mismatches:
        report["repairable_violations"].append(
            {
                "code": "workbook_transaction_derived_column_formula_mismatch",
                "cells": formula_mismatches[:_MAX_REPORTED_CELLS],
                "changed_cell_count": len(formula_mismatches),
                "derivation": derivation,
                "streaming_large_workbook": True,
            }
        )


def _validate_streaming_row_reorder(
    raw: StreamingWorkbook,
    output: StreamingWorkbook,
    *,
    layout: dict[str, Any],
    report: dict[str, Any],
) -> None:
    sheet_name = str(layout.get("source_sheet") or "")
    table_range = str(layout.get("table_range") or "")
    if sheet_name not in raw.sheet_names or sheet_name not in output.sheet_names:
        report["hard_violations"].append(
            {
                "code": "workbook_transaction_row_reorder_source_sheet_missing",
                "sheet": sheet_name,
            }
        )
        return
    try:
        min_column, min_row, max_column, max_row = range_boundaries(table_range)
    except ValueError:
        report["hard_violations"].append(
            {
                "code": "workbook_transaction_row_reorder_contract_invalid",
                "table_range": table_range,
            }
        )
        return
    header_row = int(layout.get("header_row") or min_row)
    data_start_row = int(layout.get("data_start_row") or header_row + 1)
    raw_header, raw_rows = _streaming_table_content_signatures(
        raw,
        sheet_name=sheet_name,
        min_column=min_column,
        max_column=max_column,
        header_row=header_row,
        data_start_row=data_start_row,
        max_row=max_row,
    )
    output_header, output_rows = _streaming_table_content_signatures(
        output,
        sheet_name=sheet_name,
        min_column=min_column,
        max_column=max_column,
        header_row=header_row,
        data_start_row=data_start_row,
        max_row=max_row,
    )
    header_preserved = raw_header == output_header
    rows_preserved = raw_rows == output_rows
    report["evidence"]["row_reorder_contract"] = {
        "valid": header_preserved and rows_preserved,
        "sheet": sheet_name,
        "table_range": table_range,
        "header_preserved": header_preserved,
        "data_row_count": max(0, max_row - data_start_row + 1),
        "data_row_multiset_preserved": rows_preserved,
        "streaming_large_workbook": True,
    }
    if not header_preserved:
        report["hard_violations"].append(
            {
                "code": "workbook_transaction_row_reorder_header_changed",
                "sheet": sheet_name,
                "table_range": table_range,
            }
        )
    if not rows_preserved:
        report["hard_violations"].append(
            {
                "code": "workbook_transaction_row_reorder_changed_row_content",
                "sheet": sheet_name,
                "table_range": table_range,
                "message": (
                    "A row-sort transaction added, removed, or changed table row "
                    "content instead of only reordering complete rows."
                ),
            }
        )


def _streaming_table_content_signatures(
    workbook: StreamingWorkbook,
    *,
    sheet_name: str,
    min_column: int,
    max_column: int,
    header_row: int,
    data_start_row: int,
    max_row: int,
) -> tuple[tuple[str, ...], Counter[str]]:
    header: dict[int, str] = {}
    row_signatures: Counter[str] = Counter()
    current_row: int | None = None
    current_values: list[tuple[int, str]] = []
    observed_rows = 0

    def commit_row() -> None:
        nonlocal observed_rows
        if current_row is None:
            return
        row_signatures[_streaming_row_digest(current_values)] += 1
        observed_rows += 1

    for cell in workbook.iter_cells(sheet_name):
        if cell.column < min_column or cell.column > max_column:
            continue
        signature = repr((cell.data_type, cell.semantic_value))
        if cell.row == header_row:
            header[cell.column] = signature
            continue
        if cell.row < data_start_row or cell.row > max_row:
            continue
        if current_row != cell.row:
            commit_row()
            current_row = cell.row
            current_values = []
        if cell.semantic_value not in (None, ""):
            current_values.append((cell.column, signature))
    commit_row()
    total_rows = max(0, max_row - data_start_row + 1)
    blank_rows = max(0, total_rows - observed_rows)
    if blank_rows:
        row_signatures[_streaming_row_digest([])] += blank_rows
    return (
        tuple(header.get(column, repr(("n", None))) for column in range(min_column, max_column + 1)),
        row_signatures,
    )


def _streaming_row_digest(values: list[tuple[int, str]]) -> str:
    return hashlib.sha256(repr(values).encode("utf-8")).hexdigest()


def _streaming_derived_expected_values(
    workbook: StreamingWorkbook,
    layout: dict[str, Any],
) -> dict[tuple[str, int], Any]:
    sheet_name = str(layout.get("source_sheet") or "")
    derivation = layout.get("row_derivation")
    if sheet_name not in workbook.sheet_names or not isinstance(derivation, dict):
        return {}
    try:
        left_column = column_index_from_string(str(derivation.get("left_column") or ""))
        right_column = column_index_from_string(str(derivation.get("right_column") or ""))
    except ValueError:
        return {}
    data_start_row = int(layout.get("data_start_row") or 1)
    data_end_row = int(layout.get("data_end_row") or 0)
    source_values: dict[int, dict[int, Any]] = {}
    for cell in workbook.iter_cells(sheet_name):
        if not data_start_row <= cell.row <= data_end_row:
            continue
        if cell.column not in {left_column, right_column}:
            continue
        source_values.setdefault(cell.row, {})[cell.column] = cell.semantic_value
    result: dict[tuple[str, int], Any] = {}
    operator = str(derivation.get("operator") or "")
    for row, values in source_values.items():
        valid, expected = _derived_expected_value(
            left=values.get(left_column),
            right=values.get(right_column),
            operator=operator,
        )
        if valid:
            result[(sheet_name, row)] = expected
    return result


def _typed_target_coordinates(contract: WorkbookSemanticContract) -> set[tuple[str, str]]:
    result: set[tuple[str, str]] = set()
    for region in contract.write_set:
        for row, column in _range_coordinates(region.a1_range):
            result.add((region.sheet, f"{get_column_letter(column)}{row}"))
    return result


def _validate_streaming_targets(
    contract: WorkbookSemanticContract,
    target_coordinates: set[tuple[str, str]],
    snapshots: dict[tuple[str, str], tuple[StreamCell, StreamCell]],
    report: dict[str, Any],
    output_workbook: StreamingWorkbook,
    *,
    raw_workbook: StreamingWorkbook,
    dynamic_conditional_formatting_valid: bool = False,
) -> None:
    proposals = {(item.sheet, item.cell): item for item in contract.formula_proposals if item.confidence == "high"}
    changed_by_region: Counter[tuple[str, str]] = Counter()
    derived_expected = _streaming_derived_expected_values(
        raw_workbook,
        contract.output_layout_contract or {},
    )
    derivation = contract.output_layout_contract.get("row_derivation")
    literal_output_allowed = bool(
        isinstance(derivation, dict)
        and not derivation.get("formula_output_required")
    )

    for sheet, coordinate in target_coordinates:
        row, column = coordinate_to_tuple(coordinate)
        raw_cell, out_cell = snapshots.get(
            (sheet, coordinate),
            (_blank_stream_cell(row, column), _blank_stream_cell(row, column)),
        )
        if not _equivalent_stream_cell(raw_cell, out_cell):
            for region in contract.write_set:
                if region.sheet == sheet and _cell_in_ranges(sheet, row, column, [(sheet, region.a1_range)]):
                    changed_by_region[(sheet, region.a1_range)] += 1
        observed = out_cell.semantic_value
        if isinstance(observed, str) and any(error in observed.upper() for error in _FORMULA_ERRORS):
            report["hard_violations"].append(
                {
                    "code": "workbook_transaction_target_formula_error",
                    "cell": f"{sheet}!{coordinate}",
                    "value": observed,
                }
            )
        proposal = proposals.get((sheet, coordinate))
        literal_match = bool(
            proposal
            and proposal.rule == "explicit_row_wise_arithmetic"
            and literal_output_allowed
            and (sheet, row) in derived_expected
            and _numeric_semantic_match(observed, derived_expected[(sheet, row)])
        )
        if proposal and _formula_key(observed) != _formula_key(proposal.formula) and not literal_match:
            report["repairable_violations"].append(
                {
                    "code": "workbook_transaction_formula_semantic_mismatch",
                    "cell": f"{sheet}!{coordinate}",
                    "expected_formula": proposal.formula,
                    "observed_value": observed,
                    "repair_rule": proposal.rule,
                    "evidence": list(proposal.evidence),
                }
            )
        if any(
            region.sheet == sheet
            and region.unit == "percent"
            and _cell_in_ranges(sheet, row, column, [(sheet, region.a1_range)])
            for region in contract.write_set
        ):
            observed_format = output_workbook.number_format(out_cell.style_id)
            if "%" not in observed_format:
                report["repairable_violations"].append(
                    {
                        "code": "workbook_transaction_percent_format_mismatch",
                        "cell": f"{sheet}!{coordinate}",
                        "observed_number_format": observed_format,
                    }
                )
    for region in contract.write_set:
        region_has_proposal = any(
            sheet == region.sheet
            and _cell_in_ranges(sheet, *coordinate_to_tuple(coordinate), [(sheet, region.a1_range)])
            for sheet, coordinate in proposals
        )
        dynamic_format_satisfied = (
            dynamic_conditional_formatting_valid
            and region.value_kind == "format"
            and (contract.formatting_contract or {}).get("mode") == "dynamic_conditional_formatting"
        )
        if (
            not changed_by_region[(region.sheet, region.a1_range)]
            and not dynamic_format_satisfied
            and (region.binding or region_has_proposal)
        ):
            report["repairable_violations"].append(
                {
                    "code": "workbook_transaction_target_unwritten",
                    "range": f"{region.sheet}!{region.a1_range}",
                    "confidence": region.confidence,
                    "evidence": list(region.evidence),
                }
            )


def _merge_stream_cells(
    raw_cells: Iterable[StreamCell],
    output_cells: Iterable[StreamCell],
) -> Iterable[tuple[StreamCell | None, StreamCell | None]]:
    raw_iterator = iter(raw_cells)
    output_iterator = iter(output_cells)
    raw = next(raw_iterator, None)
    output = next(output_iterator, None)
    while raw is not None or output is not None:
        if output is None or (raw is not None and (raw.row, raw.column) < (output.row, output.column)):
            yield raw, None
            raw = next(raw_iterator, None)
        elif raw is None or (output.row, output.column) < (raw.row, raw.column):
            yield None, output
            output = next(output_iterator, None)
        else:
            yield raw, output
            raw = next(raw_iterator, None)
            output = next(output_iterator, None)


def _blank_stream_cell(row: int, column: int) -> StreamCell:
    return StreamCell(
        row=row,
        column=column,
        coordinate=f"{get_column_letter(column)}{row}",
        value=None,
        formula=None,
        style_id=0,
        data_type="n",
    )


def _equivalent_stream_cell(left: StreamCell, right: StreamCell) -> bool:
    return left.semantic_value == right.semantic_value and left.style_id == right.style_id


def apply_cell_transaction(
    *,
    source_candidate: Path,
    output_path: Path,
    actions: list[dict[str, Any]],
) -> dict[str, Any]:
    """Atomically apply an audited cell patch while preserving other OOXML parts."""

    source = Path(source_candidate)
    output = Path(output_path)
    if len(actions) > _MAX_TRANSACTION_ACTIONS:
        raise ValueError(f"Transaction action limit exceeded: {len(actions)} > {_MAX_TRANSACTION_ACTIONS}")
    _validate_actions(actions)
    output.parent.mkdir(parents=True, exist_ok=True)
    source_hash = _sha256(source)
    temporary = output.with_name(f".tf-{uuid.uuid4().hex[:12]}.tmp")
    replacements: dict[str, bytes] = {}
    try:
        if not actions:
            _copy_file_atomic(source, temporary)
            os.replace(temporary, output)
            return {
                "schema_version": "dataflow.sdk_workbook_cell_transaction.v1",
                "committed": True,
                "action_count": 0,
                "source_sha256": source_hash,
                "output_sha256": _sha256(output),
                "changed_entries": [],
                "unrelated_entry_hashes_preserved": True,
            }
        with zipfile.ZipFile(source, "r") as archive:
            sheet_paths = _sheet_paths(archive)
            by_sheet: dict[str, list[dict[str, Any]]] = {}
            for action in actions:
                by_sheet.setdefault(str(action["sheet"]), []).append(action)
            missing = sorted(set(by_sheet) - set(sheet_paths))
            if missing:
                raise KeyError("Workbook sheet path not found: " + ", ".join(missing))
            for sheet_name, sheet_actions in by_sheet.items():
                entry = sheet_paths[sheet_name]
                replacements[entry] = _patch_sheet_xml(archive.read(entry), sheet_actions)
            replacements["xl/workbook.xml"] = _mark_full_calculation(archive.read("xl/workbook.xml"))

            with zipfile.ZipFile(temporary, "w") as patched:
                for entry in archive.infolist():
                    patched.writestr(copy.copy(entry), replacements.get(entry.filename, archive.read(entry)))
            with zipfile.ZipFile(temporary, "r") as verification:
                unrelated_preserved = all(
                    hashlib.sha256(archive.read(entry)).digest()
                    == hashlib.sha256(verification.read(entry)).digest()
                    for entry in archive.namelist()
                    if entry not in replacements
                )
            if not unrelated_preserved:
                raise RuntimeError("OOXML transaction changed an unrelated package entry")
            changed_entries = sorted(
                entry for entry, payload in replacements.items() if payload != archive.read(entry)
            )
        if _sha256(source) != source_hash:
            raise RuntimeError("Source candidate changed during transaction")
        os.replace(temporary, output)
        return {
            "schema_version": "dataflow.sdk_workbook_cell_transaction.v1",
            "committed": True,
            "action_count": len(actions),
            "source_sha256": source_hash,
            "output_sha256": _sha256(output),
            "changed_entries": changed_entries,
            "unrelated_entry_hashes_preserved": True,
        }
    finally:
        if temporary.exists():
            temporary.unlink()


def _validate_typed_targets(raw: Any, output: Any, contract: WorkbookSemanticContract, report: dict[str, Any]) -> None:
    proposals = {(item.sheet, item.cell): item for item in contract.formula_proposals if item.confidence == "high"}
    dynamic_formatting_valid = bool(
        (report.get("evidence") or {})
        .get("dynamic_conditional_formatting", {})
        .get("valid")
    )
    for region in contract.write_set:
        if region.sheet not in output.sheetnames or region.sheet not in raw.sheetnames:
            report["hard_violations"].append(
                {
                    "code": "workbook_transaction_target_sheet_missing",
                    "sheet": region.sheet,
                    "range": region.a1_range,
                }
            )
            continue
        raw_sheet = raw[region.sheet]
        out_sheet = output[region.sheet]
        changed = 0
        inspected = 0
        for row, column in _range_coordinates(region.a1_range):
            inspected += 1
            raw_cell = raw_sheet.cell(row=row, column=column)
            out_cell = out_sheet.cell(row=row, column=column)
            if not _equivalent_cell(raw_cell, out_cell):
                changed += 1
            value = out_cell.value
            coordinate = f"{region.sheet}!{out_cell.coordinate}"
            if isinstance(value, str) and any(error in value.upper() for error in _FORMULA_ERRORS):
                report["hard_violations"].append(
                    {
                        "code": "workbook_transaction_target_formula_error",
                        "cell": coordinate,
                        "value": value,
                    }
                )
            proposal = proposals.get((region.sheet, out_cell.coordinate))
            if proposal is None:
                continue
            literal_match = False
            if proposal.rule == "explicit_row_wise_arithmetic":
                derivation = contract.output_layout_contract.get("row_derivation")
                if isinstance(derivation, dict):
                    literal_match, _expected_value = _derived_literal_matches_openpyxl(
                        raw_sheet,
                        row=row,
                        observed=value,
                        derivation=derivation,
                    )
            if _formula_key(value) != _formula_key(proposal.formula) and not literal_match:
                report["repairable_violations"].append(
                    {
                        "code": "workbook_transaction_formula_semantic_mismatch",
                        "cell": coordinate,
                        "expected_formula": proposal.formula,
                        "observed_value": value,
                        "repair_rule": proposal.rule,
                        "evidence": list(proposal.evidence),
                    }
                )
            if region.unit == "percent" and "%" not in str(out_cell.number_format or ""):
                report["repairable_violations"].append(
                    {
                        "code": "workbook_transaction_percent_format_mismatch",
                        "cell": coordinate,
                        "observed_number_format": str(out_cell.number_format or ""),
                    }
                )
        region_has_proposal = any(
            sheet == region.sheet and _cell_in_ranges(sheet, row, column, [(region.sheet, region.a1_range)])
            for (sheet, coordinate) in proposals
            for row, column in [coordinate_to_tuple(coordinate)]
        )
        dynamic_formatting_effect = bool(
            dynamic_formatting_valid
            and contract.formatting_contract.get("mode") == "dynamic_conditional_formatting"
            and region.value_kind == "format"
        )
        if inspected and not changed and (region.binding or region_has_proposal) and not dynamic_formatting_effect:
            report["repairable_violations"].append(
                {
                    "code": "workbook_transaction_target_unwritten",
                    "range": f"{region.sheet}!{region.a1_range}",
                    "confidence": region.confidence,
                    "evidence": list(region.evidence),
                }
            )


def _mutation_report(
    *,
    instruction: str,
    public_input: Path,
    candidate: Path,
    authorized: list[tuple[str, str]],
    contract: WorkbookSemanticContract,
) -> dict[str, Any]:
    if not authorized:
        if contract.supports("new_sheet"):
            return review_workbook_mutation_evidence(
                task_objective=instruction,
                raw_workbook=public_input,
                output_workbook=candidate,
                target_ranges=[],
                workbook_task_contract={
                    "workbook_mutation_scope": {
                        "mode": "new_sheet_only",
                        "source": "compiled_public_semantic_contract",
                        "allowed_facets": ["sheet_set"],
                    }
                },
                tabular_ir={},
            )
        return {
            "schema_version": "dataflow.sdk_workbook_mutation_evidence.v1",
            "applies": False,
            "valid": contract.supports("visualization") or contract.supports("new_sheet"),
            "reason": "typed_write_set_has_no_cell_ranges",
        }
    authorized_set = set(authorized)
    allowed_facets = sorted(
        {
            facet
            for region in contract.write_set
            if (region.sheet, region.a1_range) in authorized_set
            for facet in region.allowed_facets
            if facet
        }
    )
    if contract.formatting_contract.get("mode") == "dynamic_conditional_formatting":
        allowed_facets = sorted({*allowed_facets, "conditional_formats"})
    if contract.supports("new_sheet"):
        allowed_facets = sorted({*allowed_facets, "sheet_set", "sheet_order"})
    return review_workbook_mutation_evidence(
        task_objective=instruction,
        raw_workbook=public_input,
        output_workbook=candidate,
        target_ranges=authorized,
        workbook_task_contract={
            "workbook_mutation_scope": {
                "mode": "local_ranges",
                "source": "compiled_typed_write_set",
                "allowed_facets": allowed_facets,
            }
        },
        tabular_ir={},
    )


def _is_structural_mutation_issue(code: str) -> bool:
    return any(
        token in code
        for token in (
            "sheet_set_changed",
            "sheet_order_changed",
            "merged_ranges_changed",
            "row_dimensions_changed",
            "column_dimensions_changed",
            "defined_names_changed",
            "tables_changed",
            "conditional_formats_changed",
            "existing_sheet_removed",
        )
    )


def _safe_rollback_reason(
    worksheet: Any,
    raw_cell: Any,
    out_cell: Any,
    *,
    instruction: str,
    inside_authorized: bool,
) -> str | None:
    if inside_authorized:
        return None
    raw_value = raw_cell.value
    out_value = out_cell.value
    if (
        isinstance(raw_value, str)
        and not raw_value.startswith("=")
        and _normalize(raw_value) not in _PLACEHOLDER_TEXT
        and raw_value != out_value
        and not _TEXT_REWRITE_WORDS.search(instruction or "")
    ):
        return "restore_overwritten_text_label"
    if (
        raw_value is None
        and out_value is not None
        and int(raw_cell.style_id or 0) == 0
        and _is_structural_spacer(worksheet, raw_cell)
    ):
        return "restore_structural_spacer"
    return None


def _is_structural_spacer(worksheet: Any, target: Any) -> bool:
    for axis in ("row", "column"):
        position = int(target.column if axis == "row" else target.row)
        fixed = int(target.row if axis == "row" else target.column)
        start = end = position
        while start > 1 and end - start < 3 and _is_unstyled_blank(
            _axis_cell(worksheet, axis=axis, fixed=fixed, position=start - 1)
        ):
            start -= 1
        while end - start < 3 and _is_unstyled_blank(
            _axis_cell(worksheet, axis=axis, fixed=fixed, position=end + 1)
        ):
            end += 1
        if end - start + 1 > 3 or start <= 1:
            continue
        before = _axis_cell(worksheet, axis=axis, fixed=fixed, position=start - 1)
        after = _axis_cell(worksheet, axis=axis, fixed=fixed, position=end + 1)
        if before.value is None or after.value is None:
            continue
        before_formula = _is_formula(before.value)
        after_formula = _is_formula(after.value)
        if before_formula != after_formula:
            return True
        if before_formula and int(before.style_id or 0) != int(after.style_id or 0):
            return True
    return False


def _axis_cell(worksheet: Any, *, axis: str, fixed: int, position: int) -> Any:
    return worksheet.cell(
        row=fixed if axis == "row" else position,
        column=position if axis == "row" else fixed,
    )


def _is_unstyled_blank(cell: Any) -> bool:
    return cell.value is None and int(cell.style_id or 0) == 0


def _equivalent_cell(left: Any, right: Any) -> bool:
    return left.value == right.value and left._style == right._style


def _cell_in_ranges(sheet: str, row: int, column: int, ranges: Iterable[tuple[str, str]]) -> bool:
    for item_sheet, a1_range in ranges:
        if sheet != item_sheet:
            continue
        try:
            min_col, min_row, max_col, max_row = range_boundaries(a1_range)
        except ValueError:
            continue
        if min_row <= row <= max_row and min_col <= column <= max_col:
            return True
    return False


def _range_coordinates(a1_range: str) -> Iterable[tuple[int, int]]:
    try:
        min_col, min_row, max_col, max_row = range_boundaries(a1_range)
    except ValueError:
        return []
    result: list[tuple[int, int]] = []
    for row in range(min_row, max_row + 1):
        for column in range(min_col, max_col + 1):
            if len(result) >= 4_000:
                return result
            result.append((row, column))
    return result


def _formula_key(value: Any) -> str:
    text = str(value or "").strip().replace(" ", "")
    if text.startswith("=+"):
        text = "=" + text[2:]
    return text.casefold()


def _derived_literal_matches_openpyxl(
    worksheet: Any,
    *,
    row: int,
    observed: Any,
    derivation: dict[str, Any],
) -> tuple[bool, Any]:
    if derivation.get("formula_output_required"):
        return False, None
    left = str(derivation.get("left_column") or "").upper()
    right = str(derivation.get("right_column") or "").upper()
    if not left or not right:
        return False, None
    return _derived_literal_matches_values(
        left=worksheet[f"{left}{row}"].value,
        right=worksheet[f"{right}{row}"].value,
        observed=observed,
        operator=str(derivation.get("operator") or ""),
    )


def _derived_literal_matches_values(
    *,
    left: Any,
    right: Any,
    observed: Any,
    operator: str,
) -> tuple[bool, Any]:
    valid, expected = _derived_expected_value(left=left, right=right, operator=operator)
    if not valid:
        return False, None
    return _numeric_semantic_match(observed, expected), expected


def _derived_expected_value(*, left: Any, right: Any, operator: str) -> tuple[bool, Any]:
    if any(
        isinstance(value, bool) or not isinstance(value, (int, float))
        for value in (left, right)
    ):
        return False, None
    try:
        if operator == "+":
            expected = left + right
        elif operator == "-":
            expected = left - right
        elif operator == "*":
            expected = left * right
        elif operator == "/" and right != 0:
            expected = left / right
        else:
            return False, None
    except (ArithmeticError, TypeError, ValueError):
        return False, None
    return True, expected


def _numeric_semantic_match(observed: Any, expected: Any) -> bool:
    if any(
        isinstance(value, bool) or not isinstance(value, (int, float))
        for value in (observed, expected)
    ):
        return False
    return math.isclose(float(observed), float(expected), rel_tol=1e-9, abs_tol=1e-9)


def _is_formula(value: Any) -> bool:
    return isinstance(value, str) and value.startswith("=")


def _normalize(value: Any) -> str:
    return re.sub(r"[^a-z0-9%]+", " ", str(value or "").casefold()).strip()


def _validate_actions(actions: list[dict[str, Any]]) -> None:
    seen: dict[tuple[str, str], Any] = {}
    for action in actions:
        sheet = str(action.get("sheet") or "")
        coordinate = str(action.get("cell") or "").replace("$", "").upper()
        if not sheet or _CELL_RE.fullmatch(coordinate) is None:
            raise ValueError(f"Invalid transaction action target: {sheet}!{coordinate}")
        key = (sheet, coordinate)
        value = action.get("new_value")
        if key in seen and seen[key] != value:
            raise ValueError(f"Conflicting transaction actions for {sheet}!{coordinate}")
        seen[key] = value


def _copy_file_atomic(source: Path, temporary: Path) -> None:
    with source.open("rb") as input_handle, temporary.open("wb") as output_handle:
        for chunk in iter(lambda: input_handle.read(1024 * 1024), b""):
            output_handle.write(chunk)


def _sheet_paths(archive: zipfile.ZipFile) -> dict[str, str]:
    workbook = ElementTree.fromstring(archive.read("xl/workbook.xml"))
    relationships = ElementTree.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
    targets = {
        str(item.attrib.get("Id")): str(item.attrib.get("Target"))
        for item in relationships.findall(f"{{{_PACKAGE_REL}}}Relationship")
    }
    result: dict[str, str] = {}
    for sheet in workbook.findall(f".//{{{_MAIN}}}sheet"):
        name = str(sheet.attrib.get("name") or "")
        relationship_id = str(sheet.attrib.get(f"{{{_REL}}}id") or "")
        target = targets.get(relationship_id)
        if not name or not target:
            continue
        normalized = posixpath.normpath(posixpath.join("xl", target.lstrip("/")))
        if normalized.startswith("xl/xl/"):
            normalized = normalized[3:]
        result[name] = normalized
    return result


def _patch_sheet_xml(payload: bytes, actions: list[dict[str, Any]]) -> bytes:
    root = ElementTree.fromstring(payload)
    sheet_data = root.find(f"{{{_MAIN}}}sheetData")
    if sheet_data is None:
        raise ValueError("Worksheet has no sheetData element")
    for action in sorted(actions, key=lambda item: coordinate_to_tuple(str(item["cell"]))):
        coordinate = str(action["cell"]).replace("$", "").upper()
        row_number, _ = coordinate_to_tuple(coordinate)
        row = _find_or_create_row(sheet_data, row_number)
        cell = _find_cell(row, coordinate)
        value = action.get("new_value")
        style_id = int(action.get("new_style_id") or 0)
        if value is None and style_id == 0:
            if cell is not None:
                row.remove(cell)
            continue
        if cell is None:
            cell = ElementTree.Element(f"{{{_MAIN}}}c", {"r": coordinate})
            _insert_cell(row, cell)
        _write_cell(cell, value=value, style_id=style_id)
    return ElementTree.tostring(root, encoding="utf-8", xml_declaration=False)


def _find_or_create_row(sheet_data: Any, row_number: int) -> Any:
    rows = list(sheet_data.findall(f"{{{_MAIN}}}row"))
    for row in rows:
        if int(row.attrib.get("r") or 0) == row_number:
            return row
    row = ElementTree.Element(f"{{{_MAIN}}}row", {"r": str(row_number)})
    for index, existing in enumerate(rows):
        if int(existing.attrib.get("r") or 0) > row_number:
            sheet_data.insert(index, row)
            return row
    sheet_data.append(row)
    return row


def _find_cell(row: Any, coordinate: str) -> Any | None:
    return next(
        (cell for cell in row.findall(f"{{{_MAIN}}}c") if str(cell.attrib.get("r") or "").upper() == coordinate),
        None,
    )


def _insert_cell(row: Any, cell: Any) -> None:
    _, target_column = coordinate_to_tuple(str(cell.attrib["r"]))
    existing = list(row.findall(f"{{{_MAIN}}}c"))
    for index, item in enumerate(existing):
        _, column = coordinate_to_tuple(str(item.attrib.get("r") or "A1"))
        if column > target_column:
            row.insert(index, cell)
            return
    row.append(cell)


def _write_cell(cell: Any, *, value: Any, style_id: int) -> None:
    coordinate = str(cell.attrib.get("r") or "")
    cell.attrib.clear()
    cell.attrib["r"] = coordinate
    if style_id:
        cell.attrib["s"] = str(style_id)
    for child in list(cell):
        cell.remove(child)
    if value is None:
        return
    if isinstance(value, str) and value.startswith("="):
        formula = ElementTree.SubElement(cell, f"{{{_MAIN}}}f")
        formula.text = value[1:]
        return
    if isinstance(value, bool):
        cell.attrib["t"] = "b"
        node = ElementTree.SubElement(cell, f"{{{_MAIN}}}v")
        node.text = "1" if value else "0"
        return
    if isinstance(value, (int, float)):
        node = ElementTree.SubElement(cell, f"{{{_MAIN}}}v")
        node.text = str(value)
        return
    if isinstance(value, str) and value.startswith("#"):
        cell.attrib["t"] = "e"
        node = ElementTree.SubElement(cell, f"{{{_MAIN}}}v")
        node.text = value
        return
    cell.attrib["t"] = "inlineStr"
    inline = ElementTree.SubElement(cell, f"{{{_MAIN}}}is")
    text = ElementTree.SubElement(inline, f"{{{_MAIN}}}t")
    rendered = str(value)
    if rendered != rendered.strip():
        text.attrib[_XML_SPACE] = "preserve"
    text.text = rendered


def _mark_full_calculation(payload: bytes) -> bytes:
    text = payload.decode("utf-8")
    match = re.search(r"<calcPr\b(?P<attributes>[^>]*)/?>", text)
    if match is None:
        closing = re.search(r"</workbook>\s*$", text)
        if closing is None:
            return payload
        node = '<calcPr calcMode="auto" fullCalcOnLoad="1" forceFullCalc="1"/>'
        return (text[: closing.start()] + node + text[closing.start() :]).encode("utf-8")
    node = match.group(0)
    for name, value in (("calcMode", "auto"), ("fullCalcOnLoad", "1"), ("forceFullCalc", "1")):
        if re.search(rf"\b{name}=", node):
            node = re.sub(rf"\b{name}=([\"'])[^\"']*\1", f'{name}="{value}"', node)
        else:
            insert = node.rfind("/>")
            if insert < 0:
                insert = node.rfind(">")
            node = node[:insert] + f' {name}="{value}"' + node[insert:]
    return (text[: match.start()] + node + text[match.end() :]).encode("utf-8")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()
