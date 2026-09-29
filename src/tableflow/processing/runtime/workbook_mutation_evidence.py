from __future__ import annotations

import hashlib
import os
import tempfile
from dataclasses import asdict
from pathlib import Path
from typing import Any, Iterable

from openpyxl import load_workbook
from openpyxl.formula.tokenizer import TokenizerError
from openpyxl.utils import range_boundaries

from .intent_classification import extract_workbook_intent
from .context_lifecycle_r2.scope_policy import advisory_scope

_ALL_FACETS = {
    "cell_values",
    "cell_formulas",
    "cell_styles",
    "sheet_set",
    "sheet_order",
    "merged_ranges",
    "row_dimensions",
    "column_dimensions",
    "defined_names",
    "tables",
    "conditional_formats",
}


def review_workbook_mutation_evidence(
    *,
    task_objective: str,
    raw_workbook: Path,
    output_workbook: Path,
    target_ranges: list[tuple[str, str]],
    workbook_task_contract: dict[str, Any] | None = None,
    tabular_ir: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Enforce a public write set by diffing the raw and candidate workbooks.

    The scope may come from explicit target ranges, a public new-sheet request,
    or an explicit global mutation declaration in the task contract/IR. No
    benchmark answer, evaluator, or reference workbook is accepted here.
    """

    scope = _mutation_scope(
        task_objective=task_objective,
        target_ranges=target_ranges,
        workbook_task_contract=workbook_task_contract or {},
        tabular_ir=tabular_ir or {},
    )
    check = {
        "schema_version": "dataflow.sdk_workbook_mutation_evidence.v1",
        "source": "raw_public_workbook_candidate_diff",
        "applies": True,
        "valid": True,
        "scope": scope,
        "blocking_issues": [],
        "warnings": [],
        "evidence": {},
    }
    if scope["mode"] == "unresolved":
        check["valid"] = False
        check["blocking_issues"].append(
            {
                "code": "workbook_public_write_set_unresolved",
                "message": "No public target range or explicit workbook mutation scope was available.",
                "repair_scope": "workbook_write_set_evidence",
                "repair_hint": (
                    "Bind an exact public target range/write set, or provide an explicit global mutation "
                    "scope in the public task contract or operation IR before editing the workbook."
                ),
            }
        )
        return check

    try:
        raw_wb = load_workbook(raw_workbook, data_only=False)
        out_wb = load_workbook(output_workbook, data_only=False)
    except Exception as exc:
        check["valid"] = False
        check["blocking_issues"].append(
            {
                "code": "workbook_mutation_evidence_unreadable",
                "message": f"Could not compare public workbook mutation evidence: {type(exc).__name__}: {exc}",
                "repair_scope": "workbook_artifact",
            }
        )
        return check

    try:
        diff = _workbook_diff(raw_wb, out_wb, scope)
        if diff.get("outside_write_set_cells") and _workbook_runtime_v2_enabled():
            try:
                with tempfile.TemporaryDirectory(prefix="tableflow-style-normalization-") as temporary:
                    normalized_path = Path(temporary) / "roundtrip.xlsx"
                    raw_wb.save(normalized_path)
                    normalized_wb = load_workbook(normalized_path, data_only=False)
                    try:
                        diff = _workbook_diff(
                            raw_wb,
                            out_wb,
                            scope,
                            serializer_normalized_wb=normalized_wb,
                        )
                    finally:
                        normalized_wb.close()
            except Exception as exc:
                check["warnings"].append(
                    {
                        "code": "workbook_serializer_normalization_probe_failed",
                        "message": f"Could not isolate serializer-only style changes: {type(exc).__name__}: {exc}",
                    }
                )
    finally:
        raw_wb.close()
        out_wb.close()

    check["evidence"] = diff
    check.update(
        {
            "new_sheets": diff["new_sheets"],
            "missing_existing_sheets": diff["missing_sheets"],
            "changed_existing_cell_count": diff["outside_write_set_cell_change_count"],
            "changed_existing_cells": diff["outside_write_set_cells"],
        }
    )
    issues = _mutation_issues(scope, diff)
    if issues:
        check["valid"] = False
        check["blocking_issues"] = issues
    return check


def _mutation_scope(
    *,
    task_objective: str,
    target_ranges: list[tuple[str, str]],
    workbook_task_contract: dict[str, Any],
    tabular_ir: dict[str, Any],
) -> dict[str, Any]:
    declared = _declared_scope(workbook_task_contract) or _ir_scope(tabular_ir)
    if declared:
        mode = _normalize_mode(declared.get("mode"))
        facets = _normalize_facets(declared.get("allowed_facets") or declared.get("facets"))
        target_sheets = _strings(declared.get("target_sheets")) or {sheet for sheet, _ in target_ranges if sheet}
        if mode == "global_workbook" and not facets:
            facets = set(_ALL_FACETS)
        elif mode == "global_sheets" and not facets:
            facets = {
                "cell_values",
                "cell_formulas",
                "cell_styles",
                "merged_ranges",
                "row_dimensions",
                "column_dimensions",
                "tables",
                "conditional_formats",
            }
        if mode == "local_ranges" and target_ranges:
            return {
                "mode": mode,
                "source": str(declared.get("source") or "public_task_contract"),
                "allowed_facets": sorted(facets),
                "target_sheets": sorted({sheet for sheet, _ in target_ranges}),
                "target_ranges": _format_ranges(target_ranges),
            }
        if mode == "new_sheet_only":
            return {
                "mode": mode,
                "source": str(declared.get("source") or "public_task_contract"),
                "allowed_facets": ["sheet_set"],
                "target_sheets": sorted(target_sheets),
                "target_ranges": [],
            }
        if mode == "global_workbook" or (mode == "global_sheets" and target_sheets):
            return {
                "mode": mode,
                "source": str(declared.get("source") or "public_task_contract"),
                "allowed_facets": sorted(facets),
                "target_sheets": sorted(target_sheets),
                "target_ranges": _format_ranges(target_ranges),
            }
    if target_ranges:
        return {
            "mode": "local_ranges",
            "source": "public_target_ranges",
            "allowed_facets": sorted(
                {
                    "cell_values",
                    "cell_formulas",
                    "cell_styles",
                    "merged_ranges",
                    "row_dimensions",
                    "column_dimensions",
                    "tables",
                    "conditional_formats",
                }
            ),
            "target_sheets": sorted({sheet for sheet, _ in target_ranges}),
            "target_ranges": _format_ranges(target_ranges),
        }
    # A phrase such as "create a new worksheet" is useful as a hint for the
    # model, but it is not a trustworthy write-set declaration.  Older code
    # promoted the heuristic to an authoritative ``new_sheet_only`` gate,
    # which could reject a valid script or hide a mixed existing-sheet edit.
    # Keep the hint for audit/debugging and require a public target range or an
    # explicit contract/IR scope before applying mutation evidence.
    advisory = advisory_scope(task_objective)
    return {
        "mode": "unresolved",
        "source": "missing_public_write_set",
        "allowed_facets": [],
        "target_sheets": [],
        "target_ranges": [],
        "scope_advisory": asdict(advisory),
    }


def _declared_scope(contract: dict[str, Any]) -> dict[str, Any] | None:
    candidates: list[dict[str, Any]] = []
    if isinstance(contract, dict):
        candidates.append(contract)
        nested = contract.get("task_contract")
        if isinstance(nested, dict):
            candidates.insert(0, nested)
    for payload in candidates:
        constraints = payload.get("excel_range_constraints")
        sources = [payload, constraints] if isinstance(constraints, dict) else [payload]
        for source in sources:
            raw = source.get("workbook_mutation_scope") or source.get("mutation_scope")
            if isinstance(raw, str):
                return {"mode": raw, "source": "public_task_contract"}
            if isinstance(raw, dict):
                result = dict(raw)
                if not result.get("target_sheets") and isinstance(source.get("public_target_sheets"), list):
                    result["target_sheets"] = list(source["public_target_sheets"])
                result.setdefault("source", "public_task_contract")
                return result
    return None


def _ir_scope(tabular_ir: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(tabular_ir, dict):
        return None
    direct = tabular_ir.get("workbook_mutation_scope")
    if isinstance(direct, dict) and _normalize_mode(direct.get("mode")) in {"global_workbook", "global_sheets"}:
        result = dict(direct)
        result.setdefault("source", "public_operation_ir")
        return result
    for node in tabular_ir.get("nodes") or []:
        if not isinstance(node, dict):
            continue
        parameters = node.get("parameters") if isinstance(node.get("parameters"), dict) else {}
        raw = parameters.get("workbook_mutation_scope")
        if isinstance(raw, dict) and _normalize_mode(raw.get("mode")) in {"global_workbook", "global_sheets"}:
            result = dict(raw)
            result.setdefault("source", "public_operation_ir")
            return result
    return None


def _workbook_diff(
    raw_wb: Any,
    out_wb: Any,
    scope: dict[str, Any],
    *,
    serializer_normalized_wb: Any | None = None,
) -> dict[str, Any]:
    raw_names = list(raw_wb.sheetnames)
    out_names = list(out_wb.sheetnames)
    raw_set = set(raw_names)
    out_set = set(out_names)
    new_sheets = [name for name in out_names if name not in raw_set]
    missing_sheets = [name for name in raw_names if name not in out_set]
    shared_sheets = [name for name in raw_names if name in out_set]
    outside_cells: list[str] = []
    outside_cell_count = 0
    inside_cell_count = 0
    outside_style_only_cells: list[str] = []
    serializer_normalized_cells: list[str] = []
    serializer_normalized_style_cells: list[str] = []
    cell_facets = {"cell_values": 0, "cell_formulas": 0, "cell_styles": 0}
    structure_changes: dict[str, list[dict[str, Any]]] = {
        "merged_ranges": [],
        "row_dimensions": [],
        "column_dimensions": [],
        "defined_names": [],
        "tables": [],
        "conditional_formats": [],
    }

    for sheet_name in shared_sheets:
        raw_ws = raw_wb[sheet_name]
        out_ws = out_wb[sheet_name]
        coordinates = set(raw_ws._cells) | set(out_ws._cells)
        for row, col in coordinates:
            raw_cell = raw_ws.cell(row=row, column=col)
            out_cell = out_ws.cell(row=row, column=col)
            changed_facets = _cell_changed_facets(raw_cell, out_cell)
            if not changed_facets:
                continue
            coordinate = f"{sheet_name}!{out_cell.coordinate}"
            outside_write_set = not _cell_change_allowed(
                scope,
                sheet_name,
                row,
                col,
                changed_facets,
            )
            if (
                outside_write_set
                and serializer_normalized_wb is not None
                and sheet_name in serializer_normalized_wb.sheetnames
            ):
                normalized_cell = serializer_normalized_wb[sheet_name].cell(row=row, column=col)
                if normalized_cell.value == out_cell.value and normalized_cell._style == out_cell._style:
                    if len(serializer_normalized_cells) < 100:
                        serializer_normalized_cells.append(coordinate)
                    if changed_facets == {"cell_styles"} and len(serializer_normalized_style_cells) < 100:
                        serializer_normalized_style_cells.append(coordinate)
                    continue
            if changed_facets == {"cell_styles"} and not _cell_change_allowed(
                scope,
                sheet_name,
                row,
                col,
                changed_facets,
            ):
                if len(outside_style_only_cells) < 100:
                    outside_style_only_cells.append(coordinate)
            for facet in changed_facets:
                cell_facets[facet] += 1
            if _cell_change_allowed(scope, sheet_name, row, col, changed_facets):
                inside_cell_count += 1
            else:
                outside_cell_count += 1
                if len(outside_cells) < 100:
                    outside_cells.append(f"{sheet_name}!{out_cell.coordinate}")

        raw_merges = {str(item) for item in raw_ws.merged_cells.ranges}
        out_merges = {str(item) for item in out_ws.merged_cells.ranges}
        for a1_range in sorted(raw_merges ^ out_merges):
            structure_changes["merged_ranges"].append(
                _structure_change(
                    sheet_name,
                    a1_range,
                    allowed=_range_change_allowed(scope, "merged_ranges", sheet_name, a1_range),
                )
            )

        for key in sorted(set(raw_ws.row_dimensions) | set(out_ws.row_dimensions), key=str):
            if _row_dimension_signature(raw_ws.row_dimensions.get(key)) == _row_dimension_signature(out_ws.row_dimensions.get(key)):
                continue
            structure_changes["row_dimensions"].append(
                _structure_change(
                    sheet_name,
                    str(key),
                    allowed=_dimension_change_allowed(scope, "row_dimensions", sheet_name, key, raw_ws, out_ws),
                )
            )
        for key in sorted(set(raw_ws.column_dimensions) | set(out_ws.column_dimensions), key=str):
            if _column_dimension_signature(raw_ws.column_dimensions.get(key)) == _column_dimension_signature(out_ws.column_dimensions.get(key)):
                continue
            structure_changes["column_dimensions"].append(
                _structure_change(
                    sheet_name,
                    str(key),
                    allowed=_dimension_change_allowed(scope, "column_dimensions", sheet_name, key, raw_ws, out_ws),
                )
            )

        raw_tables = _table_signatures(raw_ws)
        out_tables = _table_signatures(out_ws)
        for name in sorted(set(raw_tables) | set(out_tables)):
            if raw_tables.get(name) == out_tables.get(name):
                continue
            refs = [item for item in (raw_tables.get(name, {}).get("ref"), out_tables.get(name, {}).get("ref")) if item]
            allowed = bool(refs) and all(_range_change_allowed(scope, "tables", sheet_name, ref) for ref in refs)
            structure_changes["tables"].append(_structure_change(sheet_name, name, allowed=allowed))

        raw_conditional_formats = _conditional_format_signatures(raw_ws)
        out_conditional_formats = _conditional_format_signatures(out_ws)
        for signature in sorted(
            set(raw_conditional_formats) ^ set(out_conditional_formats)
        ):
            ranges = (
                raw_conditional_formats.get(signature)
                or out_conditional_formats.get(signature)
                or []
            )
            allowed = bool(ranges) and all(
                _range_change_allowed(
                    scope,
                    "conditional_formats",
                    sheet_name,
                    a1_range,
                )
                for a1_range in ranges
            )
            structure_changes["conditional_formats"].append(
                _structure_change(
                    sheet_name,
                    f"{','.join(ranges)}#{signature}",
                    allowed=allowed,
                )
            )

    raw_names_map = _defined_name_signatures(raw_wb)
    out_names_map = _defined_name_signatures(out_wb)
    for name in sorted(set(raw_names_map) | set(out_names_map)):
        if raw_names_map.get(name) == out_names_map.get(name):
            continue
        structure_changes["defined_names"].append(
            _structure_change("", name, allowed=_defined_name_change_allowed(scope, name, raw_names_map, out_names_map, new_sheets))
        )

    disallowed_structure = {
        facet: [item for item in changes if not item["allowed"]]
        for facet, changes in structure_changes.items()
    }
    total_structure_changes = sum(len(items) for items in structure_changes.values())
    sheet_order_changed = raw_names != out_names
    total_changes = outside_cell_count + inside_cell_count + total_structure_changes
    if raw_set != out_set:
        total_changes += len(raw_set ^ out_set)
    if sheet_order_changed:
        total_changes += 1
    return {
        "raw_sheet_order": raw_names,
        "output_sheet_order": out_names,
        "new_sheets": new_sheets,
        "missing_sheets": missing_sheets,
        "sheet_order_changed": sheet_order_changed,
        "existing_sheet_relative_order_changed": [name for name in out_names if name in raw_set] != [name for name in raw_names if name in out_set],
        "inside_write_set_cell_change_count": inside_cell_count,
        "outside_write_set_cell_change_count": outside_cell_count,
        "outside_write_set_cells": outside_cells,
        "outside_write_set_style_only_cells": outside_style_only_cells,
        "serializer_normalized_cells": serializer_normalized_cells,
        "serializer_normalized_cell_count": len(serializer_normalized_cells),
        "serializer_normalized_style_cells": serializer_normalized_style_cells,
        "serializer_normalized_style_cell_count": len(serializer_normalized_style_cells),
        "cell_change_facets": cell_facets,
        "structure_changes": structure_changes,
        "disallowed_structure_changes": disallowed_structure,
        "total_material_change_count": total_changes,
    }


def _mutation_issues(scope: dict[str, Any], diff: dict[str, Any]) -> list[dict[str, Any]]:
    mode = scope["mode"]
    facets = set(scope.get("allowed_facets") or [])
    target_sheets = set(scope.get("target_sheets") or [])
    new_target_sheets_only = (
        not diff["missing_sheets"]
        and bool(diff["new_sheets"])
        and set(diff["new_sheets"]).issubset(target_sheets)
    )
    issues: list[dict[str, Any]] = []
    if mode == "new_sheet_only":
        if not diff["new_sheets"]:
            issues.append(
                {
                    "code": "workbook_requested_new_sheet_missing",
                    "message": "The public task requests a new worksheet, but the output contains no new sheet.",
                    "repair_scope": "workbook_new_sheet",
                }
            )
        if diff["missing_sheets"]:
            issues.append(
                {
                    "code": "workbook_existing_sheet_removed_during_new_sheet_task",
                    "message": "Existing worksheets were removed while adding a new worksheet.",
                    "evidence": diff["missing_sheets"][:50],
                    "repair_scope": "workbook_preservation",
                }
            )
        if diff["existing_sheet_relative_order_changed"]:
            issues.append(
                {
                    "code": "workbook_existing_sheet_order_changed_during_new_sheet_task",
                    "message": "The relative order of existing worksheets changed during a new-sheet-only task.",
                    "repair_scope": "workbook_preservation",
                }
            )
    else:
        if diff["new_sheets"] or diff["missing_sheets"]:
            if "sheet_set" not in facets and not new_target_sheets_only:
                issues.append(
                    {
                        "code": "workbook_sheet_set_changed_outside_write_set",
                        "message": "The candidate changed the workbook sheet set without public scope for that mutation.",
                        "evidence": {"new": diff["new_sheets"], "missing": diff["missing_sheets"]},
                        "repair_scope": "workbook_preservation",
                    }
                )
        append_only_target_creation = new_target_sheets_only and not diff["existing_sheet_relative_order_changed"]
        if diff["sheet_order_changed"] and "sheet_order" not in facets and not append_only_target_creation:
            issues.append(
                {
                    "code": "workbook_sheet_order_changed_outside_write_set",
                    "message": "The candidate changed worksheet order without public scope for that mutation.",
                    "repair_scope": "workbook_preservation",
                }
            )

    if diff["outside_write_set_cell_change_count"]:
        issues.append(
            {
                "code": (
                    "workbook_existing_content_changed_during_new_sheet_task"
                    if mode == "new_sheet_only"
                    else "workbook_cells_changed_outside_public_write_set"
                ),
                "message": (
                    "Existing worksheet content changed during a new-sheet-only task."
                    if mode == "new_sheet_only"
                    else "Cell values, formulas, or styles changed outside the public write set."
                ),
                "evidence": diff["outside_write_set_cells"],
                "changed_cell_count": diff["outside_write_set_cell_change_count"],
                "repair_scope": "workbook_preservation",
            }
        )
    for facet, changes in diff["disallowed_structure_changes"].items():
        if not changes:
            continue
        issues.append(
            {
                "code": f"workbook_{facet}_changed_outside_public_write_set",
                "message": f"Workbook {facet.replace('_', ' ')} changed outside the public write set.",
                "evidence": changes[:50],
                "changed_item_count": len(changes),
                "repair_scope": "workbook_preservation",
            }
        )
    if mode in {"global_workbook", "global_sheets"} and diff["total_material_change_count"] == 0:
        issues.append(
            {
                "code": "workbook_declared_global_mutation_unchanged",
                "message": "The public task declares a global workbook mutation, but the candidate is materially unchanged.",
                "repair_scope": "workbook_global_mutation",
            }
        )
    return issues


def _cell_changed_facets(raw_cell: Any, out_cell: Any) -> set[str]:
    facets: set[str] = set()
    if raw_cell.value != out_cell.value:
        raw_formula = isinstance(raw_cell.value, str) and raw_cell.value.startswith("=")
        out_formula = isinstance(out_cell.value, str) and out_cell.value.startswith("=")
        facets.add("cell_formulas" if raw_formula or out_formula else "cell_values")
    if raw_cell._style != out_cell._style:
        facets.add("cell_styles")
    return facets


def _cell_change_allowed(scope: dict[str, Any], sheet: str, row: int, col: int, facets: set[str]) -> bool:
    allowed_facets = set(scope.get("allowed_facets") or [])
    if not facets.issubset(allowed_facets):
        return False
    mode = scope["mode"]
    if mode == "global_workbook":
        return True
    if mode == "global_sheets":
        return not scope.get("target_sheets") or sheet in set(scope["target_sheets"])
    if mode == "local_ranges":
        return _cell_in_ranges(sheet, row, col, scope.get("target_ranges") or [])
    return False


def _range_change_allowed(scope: dict[str, Any], facet: str, sheet: str, a1_range: str) -> bool:
    if facet not in set(scope.get("allowed_facets") or []):
        return False
    mode = scope["mode"]
    if mode == "global_workbook":
        return True
    if mode == "global_sheets":
        return not scope.get("target_sheets") or sheet in set(scope["target_sheets"])
    if mode == "local_ranges":
        return _range_inside_ranges(sheet, a1_range, scope.get("target_ranges") or [])
    return False


def _dimension_change_allowed(scope: dict[str, Any], facet: str, sheet: str, key: Any, raw_ws: Any, out_ws: Any) -> bool:
    if facet not in set(scope.get("allowed_facets") or []):
        return False
    mode = scope["mode"]
    if mode == "global_workbook":
        return True
    if mode == "global_sheets":
        return not scope.get("target_sheets") or sheet in set(scope["target_sheets"])
    if mode != "local_ranges":
        return False
    ranges = _parsed_scope_ranges(scope, sheet)
    if facet == "row_dimensions":
        try:
            row = int(key)
        except (TypeError, ValueError):
            return False
        used_max_col = max(raw_ws.max_column, out_ws.max_column)
        return any(min_row <= row <= max_row and min_col == 1 and max_col >= used_max_col for min_col, min_row, max_col, max_row in ranges)
    from openpyxl.utils import column_index_from_string

    try:
        col = column_index_from_string(str(key).split(":", 1)[0])
    except ValueError:
        return False
    used_max_row = max(raw_ws.max_row, out_ws.max_row)
    return any(min_col <= col <= max_col and min_row == 1 and max_row >= used_max_row for min_col, min_row, max_col, max_row in ranges)


def _defined_name_change_allowed(
    scope: dict[str, Any],
    name: str,
    raw_names: dict[str, dict[str, Any]],
    out_names: dict[str, dict[str, Any]],
    new_sheets: list[str],
) -> bool:
    if scope["mode"] == "new_sheet_only" and name not in raw_names:
        destinations = out_names.get(name, {}).get("destinations") or []
        return bool(destinations) and all(sheet in set(new_sheets) for sheet, _ in destinations)
    if "defined_names" not in set(scope.get("allowed_facets") or []):
        return False
    if scope["mode"] == "global_workbook":
        return True
    destinations = (raw_names.get(name, {}).get("destinations") or []) + (out_names.get(name, {}).get("destinations") or [])
    if scope["mode"] == "global_sheets":
        sheets = set(scope.get("target_sheets") or [])
        return bool(destinations) and (not sheets or all(sheet in sheets for sheet, _ in destinations))
    return bool(destinations) and all(_range_inside_ranges(sheet, a1_range, scope.get("target_ranges") or []) for sheet, a1_range in destinations)


def _cell_in_ranges(sheet: str, row: int, col: int, formatted_ranges: list[str]) -> bool:
    return any(min_row <= row <= max_row and min_col <= col <= max_col for min_col, min_row, max_col, max_row in _parsed_formatted_ranges(formatted_ranges, sheet))


def _range_inside_ranges(sheet: str, a1_range: str, formatted_ranges: list[str]) -> bool:
    try:
        min_col, min_row, max_col, max_row = range_boundaries(a1_range.replace("$", ""))
    except ValueError:
        return False
    return any(
        outer_min_col <= min_col <= max_col <= outer_max_col and outer_min_row <= min_row <= max_row <= outer_max_row
        for outer_min_col, outer_min_row, outer_max_col, outer_max_row in _parsed_formatted_ranges(formatted_ranges, sheet)
    )


def _parsed_scope_ranges(scope: dict[str, Any], sheet: str) -> list[tuple[int, int, int, int]]:
    return _parsed_formatted_ranges(scope.get("target_ranges") or [], sheet)


def _parsed_formatted_ranges(formatted_ranges: list[str], sheet: str) -> list[tuple[int, int, int, int]]:
    result: list[tuple[int, int, int, int]] = []
    for item in formatted_ranges:
        if "!" not in item:
            continue
        item_sheet, a1_range = item.rsplit("!", 1)
        if item_sheet != sheet:
            continue
        try:
            result.append(range_boundaries(a1_range.replace("$", "")))
        except ValueError:
            continue
    return result


def _row_dimension_signature(value: Any) -> tuple[Any, ...] | None:
    if value is None:
        return None
    return (value.height, value.hidden, value.outlineLevel, value.collapsed, value.style, value.thickTop, value.thickBot)


def _column_dimension_signature(value: Any) -> tuple[Any, ...] | None:
    if value is None:
        return None
    return (value.min, value.max, value.width, value.hidden, value.outlineLevel, value.collapsed, value.bestFit, value.style)


def _table_signatures(ws: Any) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for name in ws.tables.keys():
        table = ws.tables[name]
        style = table.tableStyleInfo
        result[str(name)] = {
            "ref": str(table.ref),
            "display_name": str(table.displayName),
            "totals_row_shown": table.totalsRowShown,
            "style": None
            if style is None
            else (style.name, style.showFirstColumn, style.showLastColumn, style.showRowStripes, style.showColumnStripes),
        }
    return result


def _conditional_format_signatures(ws: Any) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    for item in ws.conditional_formatting:
        ranges = [part for part in str(getattr(item, "sqref", "")).split() if part]
        rules = []
        for rule in getattr(item, "rules", []) or []:
            rules.append(
                (
                    getattr(rule, "type", None),
                    getattr(rule, "operator", None),
                    tuple(getattr(rule, "formula", None) or ()),
                    getattr(rule, "aboveAverage", None),
                    getattr(rule, "percent", None),
                    getattr(rule, "rank", None),
                    getattr(rule, "dxfId", None),
                    str(getattr(rule, "dxf", None)),
                )
            )
        payload = repr((tuple(ranges), tuple(rules))).encode("utf-8")
        signature = hashlib.sha256(payload).hexdigest()[:20]
        result[signature] = ranges
    return result


def _defined_name_signatures(wb: Any) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for name, value in wb.defined_names.items():
        destinations: list[tuple[str, str]] = []
        parse_error: str | None = None
        try:
            destinations = [(str(sheet), str(a1_range).replace("$", "")) for sheet, a1_range in value.destinations]
        except (AttributeError, TypeError, ValueError, TokenizerError) as exc:
            if isinstance(exc, TokenizerError) and not _workbook_runtime_v2_enabled():
                raise
            destinations = []
            parse_error = type(exc).__name__
        result[str(name)] = {
            "attr_text": str(getattr(value, "attr_text", "") or ""),
            "local_sheet_id": getattr(value, "localSheetId", None),
            "hidden": getattr(value, "hidden", None),
            "destinations": destinations,
            **({"destination_parse_error": parse_error} if parse_error else {}),
        }
    return result


def _workbook_runtime_v2_enabled() -> bool:
    true_values = {"1", "true", "yes", "on", "enabled"}
    return any(
        os.getenv(name, "1").strip().casefold() in true_values
        for name in (
            "DF_PROCESSING_SDK_WORKBOOK_RUNTIME_V2",
            "DF_PROCESSING_SDK_WORKBOOK_SEMANTIC_ENGINE_V1",
        )
    )


def _structure_change(sheet: str, item: str, *, allowed: bool) -> dict[str, Any]:
    return {"sheet": sheet, "item": item, "allowed": bool(allowed)}


def _normalize_mode(value: Any) -> str:
    normalized = str(value or "").strip().lower().replace("-", "_").replace(" ", "_")
    aliases = {
        "global": "global_workbook",
        "whole_workbook": "global_workbook",
        "entire_workbook": "global_workbook",
        "all_workbook": "global_workbook",
        "sheet": "global_sheets",
        "whole_sheet": "global_sheets",
        "entire_sheet": "global_sheets",
    }
    return aliases.get(normalized, normalized)


def _normalize_facets(values: Any) -> set[str]:
    aliases = {
        "cells": {"cell_values", "cell_formulas", "cell_styles"},
        "values": {"cell_values"},
        "formulas": {"cell_formulas"},
        "styles": {"cell_styles"},
        "conditional_formatting": {"conditional_formats"},
        "conditional_formats": {"conditional_formats"},
        "structure": {"sheet_set", "sheet_order", "merged_ranges", "row_dimensions", "column_dimensions", "defined_names", "tables"},
        "sheets": {"sheet_set", "sheet_order"},
        "dimensions": {"row_dimensions", "column_dimensions"},
        "names": {"defined_names"},
        "merges": {"merged_ranges"},
    }
    result: set[str] = set()
    for value in _strings(values):
        normalized = value.lower().replace("-", "_").replace(" ", "_")
        result.update(aliases.get(normalized, {normalized} if normalized in _ALL_FACETS else set()))
    return result


def _strings(values: Any) -> set[str]:
    if isinstance(values, str):
        return {values} if values.strip() else set()
    if isinstance(values, Iterable) and not isinstance(values, (dict, bytes)):
        return {str(item).strip() for item in values if str(item).strip()}
    return set()


def _format_ranges(ranges: list[tuple[str, str]]) -> list[str]:
    return [f"{sheet}!{a1_range}" for sheet, a1_range in ranges]


def _task_requests_new_sheet_only(task_objective: str) -> bool:
    """Use the shared intent evidence instead of a second phrase classifier.

    Without an explicit range or a declared broader scope, a new-sheet
    request authorizes the added output sheet but never mutation of an
    existing sheet. Mixed tasks therefore remain conservative by default.
    """

    return "new_sheet" in extract_workbook_intent(task_objective)["capabilities"]
