"""One-pass public-only local repair for workbook transactions."""

from __future__ import annotations

import hashlib
import os
import uuid
from collections import Counter
from pathlib import Path
from typing import Any

from openpyxl import load_workbook

from .workbook_semantic_compiler import FormulaProposal, WorkbookSemanticContract
from .workbook_streaming import StreamCell, StreamingWorkbook, is_large_workbook_package
from .workbook_transaction import apply_cell_transaction, validate_workbook_transaction


_FORMULA_ERRORS = ("#REF!", "#DIV/0!", "#VALUE!", "#NAME?", "#N/A", "#NUM!")
_MAX_LOCAL_REPAIR_ACTIONS = 128


def run_bounded_local_repair(
    *,
    public_input: Path,
    candidate: Path,
    output_path: Path,
    instruction: str,
    contract: WorkbookSemanticContract,
    initial_validation: dict[str, Any] | None = None,
    max_actions: int = _MAX_LOCAL_REPAIR_ACTIONS,
) -> dict[str, Any]:
    """Repair one candidate once, validate it, and commit only if it improves.

    The engine never invents numeric values.  It may restore independently
    protected input cells or write formulas whose translations are proven by
    public neighbours / an explicit public cross-sheet link.
    """

    public_input = Path(public_input)
    candidate = Path(candidate)
    output_path = Path(output_path)
    initial = initial_validation or validate_workbook_transaction(
        public_input=public_input,
        candidate=candidate,
        instruction=instruction,
        contract=contract,
    )
    report: dict[str, Any] = {
        "schema_version": "dataflow.sdk_bounded_local_repair.v1",
        "source": "public_semantic_contract_and_transaction_evidence_only",
        "public_input": str(public_input),
        "candidate": str(candidate),
        "output": str(output_path),
        "oracle_data_read": False,
        "evaluator_feedback_read": False,
        "model_calls_made": 0,
        "pass_limit": 1,
        "initial_validation": initial,
        "actions": [],
        "action_counts": {},
        "skipped_proposals": [],
        "committed": False,
        "commit_reason": "",
    }
    candidate_hash = _sha256(candidate)
    public_hash = _sha256(public_input)
    if (
        initial.get("valid") is True
        and not initial.get("hard_violations")
        and not initial.get("repairable_violations")
    ):
        _copy_candidate(candidate, output_path)
        report["commit_reason"] = "candidate_already_valid"
        report["final_validation"] = initial
        report["output_sha256"] = _sha256(output_path)
        report["unresolved"] = _unresolved_summary(initial)
        return report
    if not initial.get("safe_rollback_actions") and not contract.formula_proposals:
        _copy_candidate(candidate, output_path)
        report["commit_reason"] = "no_publicly_provable_local_action"
        report["final_validation"] = initial
        report["output_sha256"] = _sha256(output_path)
        report["unresolved"] = _unresolved_summary(initial)
        return report
    actions = (
        [dict(item) for item in initial.get("safe_rollback_actions") or []]
        if not contract.formula_proposals
        else _repair_actions(
            public_input=public_input,
            candidate=candidate,
            contract=contract,
            initial_validation=initial,
            skipped=report["skipped_proposals"],
        )
    )
    actions = _dedupe_actions(actions)
    if len(actions) > max(0, min(int(max_actions), _MAX_LOCAL_REPAIR_ACTIONS)):
        report["commit_reason"] = "bounded_action_limit_exceeded"
        _copy_candidate(candidate, output_path)
        report["final_validation"] = initial
        report["output_sha256"] = _sha256(output_path)
        return report

    structural_shift = _structural_label_shift(actions)
    if structural_shift is not None:
        # A run of labels shifted by the same row offset is evidence of a
        # structural row edit, not independent cell overwrites.  Restoring
        # only the labels would leave formulas and formats misaligned.
        report["blocked_actions"] = actions
        report["blocked_action_counts"] = dict(
            sorted(Counter(str(item["rule"]) for item in actions).items())
        )
        report["structural_repair_required"] = structural_shift
        report["commit_reason"] = "structural_label_shift_requires_row_transaction"
        _copy_candidate(candidate, output_path)
        report["final_validation"] = initial
        report["output_sha256"] = _sha256(output_path)
        report["unresolved"] = _unresolved_summary(initial)
        return report

    report["actions"] = actions
    report["action_counts"] = dict(sorted(Counter(str(item["rule"]) for item in actions).items()))
    if not actions:
        _copy_candidate(candidate, output_path)
        report["commit_reason"] = "no_publicly_provable_local_action"
        report["final_validation"] = initial
        report["output_sha256"] = _sha256(output_path)
        return report

    staging = output_path.with_name(f".tf-{uuid.uuid4().hex[:12]}.stage{output_path.suffix}")
    try:
        transaction = apply_cell_transaction(
            source_candidate=candidate,
            output_path=staging,
            actions=actions,
        )
        final = validate_workbook_transaction(
            public_input=public_input,
            candidate=staging,
            instruction=instruction,
            contract=contract,
        )
        report["cell_transaction"] = transaction
        report["final_validation"] = final
        accepted, reason = _repair_improves(initial, final, actions)
        if accepted:
            output_path.parent.mkdir(parents=True, exist_ok=True)
            os.replace(staging, output_path)
            report["committed"] = True
            report["commit_reason"] = reason
        else:
            _copy_candidate(candidate, output_path)
            report["commit_reason"] = reason
    finally:
        if staging.exists():
            staging.unlink()

    if _sha256(public_input) != public_hash:
        raise RuntimeError("Public input changed during local repair")
    if candidate.resolve() != output_path.resolve() and _sha256(candidate) != candidate_hash:
        raise RuntimeError("Frozen candidate changed during local repair")
    report["output_sha256"] = _sha256(output_path)
    report["unresolved"] = _unresolved_summary(report.get("final_validation") or initial)
    return report


def _repair_actions(
    *,
    public_input: Path,
    candidate: Path,
    contract: WorkbookSemanticContract,
    initial_validation: dict[str, Any],
    skipped: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    if is_large_workbook_package(public_input) or is_large_workbook_package(candidate):
        return _repair_actions_streaming(
            public_input=public_input,
            candidate=candidate,
            contract=contract,
            initial_validation=initial_validation,
            skipped=skipped,
        )
    actions = [dict(item) for item in initial_validation.get("safe_rollback_actions") or []]
    raw = load_workbook(public_input, data_only=False, keep_links=True)
    output = load_workbook(candidate, data_only=False, keep_links=True)
    try:
        repairable_cells = {
            str(item.get("cell") or "")
            for item in initial_validation.get("repairable_violations") or []
            if isinstance(item, dict) and item.get("cell")
        }
        for proposal in contract.formula_proposals:
            if proposal.confidence != "high":
                skipped.append(_skip(proposal, "proposal_confidence_below_high"))
                continue
            coordinate = f"{proposal.sheet}!{proposal.cell}"
            if proposal.sheet not in raw.sheetnames or proposal.sheet not in output.sheetnames:
                skipped.append(_skip(proposal, "proposal_sheet_missing"))
                continue
            if _proposal_creates_cycle(proposal, contract.formula_dependency_graph):
                skipped.append(_skip(proposal, "proposal_would_create_formula_cycle"))
                continue
            raw_cell = raw[proposal.sheet][proposal.cell]
            out_cell = output[proposal.sheet][proposal.cell]
            if _formula_key(out_cell.value) == _formula_key(proposal.formula):
                if coordinate in repairable_cells and int(out_cell.style_id or 0) != proposal.style_id:
                    actions.append(_proposal_action(proposal, out_cell.value, rule="restore_target_unit_format"))
                continue
            if not _formula_overwrite_supported(
                raw_value=raw_cell.value,
                candidate_value=out_cell.value,
                proposal=proposal,
                contract=contract,
            ):
                skipped.append(_skip(proposal, "existing_value_not_safe_for_deterministic_formula_replacement"))
                continue
            actions.append(
                _proposal_action(
                    proposal,
                    out_cell.value,
                    style_id=int(out_cell.style_id or proposal.style_id or 0),
                )
            )
    finally:
        raw.close()
        output.close()
    return actions


def _repair_actions_streaming(
    *,
    public_input: Path,
    candidate: Path,
    contract: WorkbookSemanticContract,
    initial_validation: dict[str, Any],
    skipped: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    actions = [dict(item) for item in initial_validation.get("safe_rollback_actions") or []]
    targets_by_sheet: dict[str, set[str]] = {}
    for proposal in contract.formula_proposals:
        targets_by_sheet.setdefault(proposal.sheet, set()).add(proposal.cell.upper())
    with StreamingWorkbook(public_input) as raw, StreamingWorkbook(candidate) as output:
        raw_cells = _stream_target_cells(raw, targets_by_sheet)
        output_cells = _stream_target_cells(output, targets_by_sheet)
        repairable_cells = {
            str(item.get("cell") or "")
            for item in initial_validation.get("repairable_violations") or []
            if isinstance(item, dict) and item.get("cell")
        }
        for proposal in contract.formula_proposals:
            if proposal.confidence != "high":
                skipped.append(_skip(proposal, "proposal_confidence_below_high"))
                continue
            coordinate = f"{proposal.sheet}!{proposal.cell}"
            if proposal.sheet not in raw.sheet_names or proposal.sheet not in output.sheet_names:
                skipped.append(_skip(proposal, "proposal_sheet_missing"))
                continue
            if _proposal_creates_cycle(proposal, contract.formula_dependency_graph):
                skipped.append(_skip(proposal, "proposal_would_create_formula_cycle"))
                continue
            raw_cell = raw_cells.get((proposal.sheet, proposal.cell.upper()))
            out_cell = output_cells.get((proposal.sheet, proposal.cell.upper()))
            raw_value = raw_cell.semantic_value if raw_cell is not None else None
            out_value = out_cell.semantic_value if out_cell is not None else None
            if _formula_key(out_value) == _formula_key(proposal.formula):
                if coordinate in repairable_cells:
                    skipped.append(_skip(proposal, "streaming_target_format_not_safely_mappable"))
                continue
            if not _formula_overwrite_supported(
                raw_value=raw_value,
                candidate_value=out_value,
                proposal=proposal,
                contract=contract,
            ):
                skipped.append(_skip(proposal, "existing_value_not_safe_for_deterministic_formula_replacement"))
                continue
            candidate_style = int(out_cell.style_id) if out_cell is not None else int(proposal.style_id or 0)
            actions.append(
                _proposal_action(
                    proposal,
                    out_value,
                    style_id=candidate_style,
                )
            )
    return actions


def _stream_target_cells(
    workbook: StreamingWorkbook,
    targets_by_sheet: dict[str, set[str]],
) -> dict[tuple[str, str], StreamCell]:
    result: dict[tuple[str, str], StreamCell] = {}
    for sheet, coordinates in targets_by_sheet.items():
        if sheet not in workbook.sheet_names or not coordinates:
            continue
        remaining = set(coordinates)
        for cell in workbook.iter_cells(sheet):
            if cell.coordinate not in remaining:
                continue
            result[(sheet, cell.coordinate)] = cell
            remaining.remove(cell.coordinate)
            if not remaining:
                break
    return result


def _formula_overwrite_supported(
    *,
    raw_value: Any,
    candidate_value: Any,
    proposal: FormulaProposal,
    contract: WorkbookSemanticContract,
) -> bool:
    if proposal.rule == "explicit_cross_sheet_link":
        return True
    if candidate_value in (None, "") or _is_formula_error(candidate_value) or _is_formula_text(candidate_value):
        return True
    if _is_formula(raw_value):
        return contract.supports("debugging")
    if _is_formula(candidate_value):
        return contract.supports("debugging") or contract.supports("formula_completion")
    region = next(
        (
            item
            for item in contract.write_set
            if item.sheet == proposal.sheet
            and _cell_inside(item.a1_range, proposal.cell)
            and item.confidence == "high"
        ),
        None,
    )
    return bool(
        region
        and region.value_kind == "formula"
        and (
            region.binding
            or "public_task_named_label" in region.evidence
            or "public_formula_run_gap" in region.evidence
            or "public_formula_outlier_consensus" in region.evidence
        )
        and proposal.rule in {"two_sided_formula_consensus", "period_aligned_formula_extension"}
    )


def _proposal_action(
    proposal: FormulaProposal,
    old_value: Any,
    *,
    rule: str | None = None,
    style_id: int | None = None,
) -> dict[str, Any]:
    return {
        "rule": rule or proposal.rule,
        "sheet": proposal.sheet,
        "cell": proposal.cell,
        "old_value": old_value,
        "new_value": proposal.formula,
        "new_style_id": int(proposal.style_id if style_id is None else style_id),
        "confidence": proposal.confidence,
        "evidence": list(proposal.evidence),
        "source_cells": list(proposal.source_cells),
    }


def _proposal_creates_cycle(proposal: FormulaProposal, graph: dict[str, Any]) -> bool:
    target = f"{proposal.sheet}!{proposal.cell}"
    if any(_dependency_contains_cell(dependency, target) for dependency in proposal.dependencies):
        return True
    nodes = graph.get("nodes") or {}
    stack = list(proposal.dependencies)
    visited: set[str] = set()
    while stack and len(visited) < 50_000:
        node = stack.pop()
        if node == target:
            return True
        if node in visited:
            continue
        visited.add(node)
        payload = nodes.get(node)
        if isinstance(payload, dict):
            stack.extend(str(item) for item in payload.get("dependencies") or [])
    return False


def _dependency_contains_cell(dependency: str, target: str) -> bool:
    from openpyxl.utils import range_boundaries
    from openpyxl.utils.cell import coordinate_to_tuple

    dependency_sheet, separator, dependency_range = str(dependency).rpartition("!")
    target_sheet, target_separator, target_cell = str(target).rpartition("!")
    if not separator or not target_separator or dependency_sheet != target_sheet:
        return False
    try:
        min_col, min_row, max_col, max_row = range_boundaries(dependency_range)
        row, column = coordinate_to_tuple(target_cell)
    except ValueError:
        return False
    return min_row <= row <= max_row and min_col <= column <= max_col


def _repair_improves(
    initial: dict[str, Any],
    final: dict[str, Any],
    actions: list[dict[str, Any]],
) -> tuple[bool, str]:
    initial_hard = _violation_keys(initial.get("hard_violations") or [])
    final_hard = _violation_keys(final.get("hard_violations") or [])
    new_hard = final_hard - initial_hard
    if new_hard:
        return False, "transaction_rolled_back_new_hard_violation"
    initial_repairable = _violation_keys(initial.get("repairable_violations") or [])
    final_repairable = _violation_keys(final.get("repairable_violations") or [])
    preservation_rules = {"restore_overwritten_text_label", "restore_structural_spacer"}
    expected_preservation_fix = any(str(item.get("rule")) in preservation_rules for item in actions)
    if expected_preservation_fix and len(final_hard) >= len(initial_hard):
        return False, "transaction_rolled_back_unresolved_preservation_violation"
    if len(final_hard) > len(initial_hard) or len(final_repairable) > len(initial_repairable):
        return False, "transaction_rolled_back_validation_regression"
    if not (
        final_hard < initial_hard
        or final_repairable < initial_repairable
        or len(final_hard) + len(final_repairable)
        < len(initial_hard) + len(initial_repairable)
    ):
        return False, "transaction_rolled_back_no_strict_validated_improvement"
    return True, "bounded_public_repair_strictly_improved_validation"


def _violation_keys(items: list[dict[str, Any]]) -> set[tuple[str, str]]:
    return {
        (str(item.get("code") or ""), str(item.get("cell") or item.get("range") or item.get("sheet") or ""))
        for item in items
        if isinstance(item, dict)
    }


def _unresolved_summary(validation: dict[str, Any]) -> dict[str, int]:
    counter = Counter(
        str(item.get("code") or "unknown")
        for key in ("hard_violations", "repairable_violations", "warnings")
        for item in validation.get(key) or []
        if isinstance(item, dict)
    )
    return dict(sorted(counter.items()))


def _dedupe_actions(actions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result: dict[tuple[str, str], dict[str, Any]] = {}
    for action in actions:
        key = (str(action.get("sheet") or ""), str(action.get("cell") or "").upper())
        current = result.get(key)
        if current is not None and current.get("new_value") != action.get("new_value"):
            raise ValueError(f"Conflicting bounded repairs for {key[0]}!{key[1]}")
        result[key] = action
    return [result[key] for key in sorted(result)]


def _structural_label_shift(actions: list[dict[str, Any]]) -> dict[str, Any] | None:
    from openpyxl.utils.cell import coordinate_to_tuple

    grouped: dict[tuple[str, int], list[tuple[int, dict[str, Any]]]] = {}
    for action in actions:
        if str(action.get("rule") or "") != "restore_overwritten_text_label":
            continue
        try:
            row, column = coordinate_to_tuple(str(action.get("cell") or ""))
        except ValueError:
            continue
        grouped.setdefault((str(action.get("sheet") or ""), column), []).append(
            (row, action)
        )

    for (sheet, column), items in grouped.items():
        public_by_row = {
            row: _label_key(action.get("new_value")) for row, action in items
        }
        for offset in (*range(-8, 0), *range(1, 9)):
            matching_rows = sorted(
                row
                for row, action in items
                if _label_key(action.get("old_value"))
                and _label_key(action.get("old_value"))
                == public_by_row.get(row + offset)
            )
            if _longest_consecutive_run(matching_rows) < 4:
                continue
            return {
                "sheet": sheet,
                "column": column,
                "row_offset": offset,
                "matching_label_count": len(matching_rows),
                "matching_rows": matching_rows,
                "evidence": "four_or_more_consecutive_labels_share_one_row_offset",
            }
    return None


def _longest_consecutive_run(rows: list[int]) -> int:
    longest = 0
    current = 0
    previous: int | None = None
    for row in rows:
        current = current + 1 if previous is not None and row == previous + 1 else 1
        longest = max(longest, current)
        previous = row
    return longest


def _label_key(value: Any) -> str:
    return " ".join(str(value or "").casefold().split())


def _skip(proposal: FormulaProposal, reason: str) -> dict[str, Any]:
    return {
        "sheet": proposal.sheet,
        "cell": proposal.cell,
        "rule": proposal.rule,
        "reason": reason,
    }


def _cell_inside(a1_range: str, coordinate: str) -> bool:
    from openpyxl.utils import range_boundaries
    from openpyxl.utils.cell import coordinate_to_tuple

    try:
        min_col, min_row, max_col, max_row = range_boundaries(a1_range)
        row, column = coordinate_to_tuple(coordinate)
    except ValueError:
        return False
    return min_row <= row <= max_row and min_col <= column <= max_col


def _is_formula(value: Any) -> bool:
    return isinstance(value, str) and value.startswith("=")


def _is_formula_error(value: Any) -> bool:
    return isinstance(value, str) and any(item in value.upper() for item in _FORMULA_ERRORS)


def _is_formula_text(value: Any) -> bool:
    return isinstance(value, str) and (value.startswith("'=") or value.startswith('"='))


def _formula_key(value: Any) -> str:
    text = str(value or "").strip().replace(" ", "")
    if text.startswith("=+"):
        text = "=" + text[2:]
    return text.casefold()


def _copy_candidate(source: Path, output: Path) -> None:
    apply_cell_transaction(source_candidate=source, output_path=output, actions=[])


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()
