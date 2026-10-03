"""Evidence-bounded repair context construction.

This module is the repair-side counterpart of :mod:`evidence_policy`.  It
intentionally accepts only execution facts, artifact checks, typed operation
graph findings, and typed formula findings.  Legacy semantic classifiers,
historical lesson packets, and benchmark-shaped repair rules never enter the
next model session.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Callable

from .evidence_policy import EvidenceSource
from .execution_events import dispatch_execution_event


def _dedupe(values: list[str]) -> list[str]:
    return list(dict.fromkeys(value for value in values if value))


def collect_repair_failures(attempt: Any) -> list[dict[str, Any]]:
    """Collect only findings authorized to influence a repair."""

    failures: list[dict[str, Any]] = []

    def add(
        issue: dict[str, Any],
        *,
        source: EvidenceSource,
        default_scope: str,
        default_code: str,
        disposition: str = "repair",
    ) -> None:
        if not isinstance(issue, dict):
            return
        issue_disposition = str(issue.get("runtime_disposition") or disposition)
        if issue_disposition not in {"repair", "hard_block"}:
            return
        failures.append(
            {
                "code": str(issue.get("code") or default_code),
                "message": str(issue.get("message") or ""),
                "source": source.value,
                "runtime_disposition": issue_disposition,
                "repair_scope": str(
                    issue.get("repair_scope")
                    or issue.get("scope")
                    or default_scope
                ),
                "directly_observed": bool(issue.get("directly_observed")),
                "evidence": {
                    key: value
                    for key, value in issue.items()
                    if key
                    in {
                        "cell",
                        "target_id",
                        "metric_id",
                        "missing_references",
                        "missing_operators",
                        "missing_functions",
                        "detected_operations",
                        "detected_target_sheets",
                        "stage",
                        "type",
                        "affected_cells",
                    }
                },
            }
        )

    execution = attempt.execution_result if isinstance(attempt.execution_result, dict) else {}
    event = execution.get("execution_event")
    if event and dispatch_execution_event(event) not in {"complete", "feedback_to_model"}:
        # A missing output after a failed runtime operation is not independent
        # evidence of a bad model answer. Preserve it for recovery, not repair.
        return []
    execution_ok = execution.get("ok")
    if execution_ok is None and "returncode" in execution:
        execution_ok = execution.get("returncode") == 0
    if execution_ok is not True:
        add(
            {
                "code": "execution_failed",
                "message": str(execution.get("stderr") or execution.get("error") or ""),
                "directly_observed": True,
            },
            source=EvidenceSource.EXECUTION_FACT,
            default_scope="generated_code_runtime",
            default_code="execution_failed",
            disposition="hard_block",
        )

    hygiene = attempt.hygiene_report if isinstance(attempt.hygiene_report, dict) else {}
    pre_execution = hygiene.get("pre_execution_script_guard")
    if isinstance(pre_execution, dict) and pre_execution.get("valid") is not True:
        for issue in pre_execution.get("issues") or []:
            add(
                issue,
                source=EvidenceSource.SYSTEM_SAFETY,
                default_scope="generated_code_safety",
                default_code="pre_execution_guard_failed",
                disposition="hard_block",
            )

    for report in attempt.finalizer_reports:
        if not isinstance(report, dict):
            continue
        if str(report.get("status") or "").casefold() in {"error", "failed", "fail"}:
            add(
                report,
                source=EvidenceSource.ARTIFACT_DIFF,
                default_scope="output_artifact",
                default_code="output_artifact_invalid",
                disposition="hard_block",
            )

    plan_report = (
        attempt.plan_conformance_report
        if isinstance(attempt.plan_conformance_report, dict)
        else {}
    )
    for issue in plan_report.get("repair_issues") or []:
        add(
            issue,
            source=EvidenceSource.MODEL_GROUNDED_PROPOSAL,
            default_scope="operation_graph_lowering",
            default_code="operation_graph_lowering_mismatch",
        )

    graph_validation = (
        attempt.operation_graph_validation
        if isinstance(attempt.operation_graph_validation, dict)
        else {}
    )
    for issue in graph_validation.get("issues") or []:
        add(
            issue,
            source=EvidenceSource.MODEL_GROUNDED_PROPOSAL,
            default_scope="operation_graph",
            default_code="operation_graph_invalid",
        )

    formula_report = (
        attempt.formula_validation_report
        if isinstance(attempt.formula_validation_report, dict)
        else {}
    )
    for field_name in ("hard_issues", "repair_issues"):
        for issue in formula_report.get(field_name) or []:
            add(
                issue,
                source=(
                    EvidenceSource.ARTIFACT_DIFF
                    if field_name == "hard_issues"
                    else EvidenceSource.MODEL_GROUNDED_PROPOSAL
                ),
                default_scope="formula_graph_lowering",
                default_code="formula_validation_failed",
                disposition="hard_block" if field_name == "hard_issues" else "repair",
            )

    workbook_diff = getattr(attempt, "workbook_artifact_diff_report", {})
    workbook_diff = workbook_diff if isinstance(workbook_diff, dict) else {}
    for field_name in ("hard_issues", "repair_issues"):
        for issue in workbook_diff.get(field_name) or []:
            add(
                issue,
                source=(
                    EvidenceSource.ARTIFACT_DIFF
                    if field_name == "hard_issues"
                    else EvidenceSource.MODEL_GROUNDED_PROPOSAL
                ),
                default_scope="workbook_write_set",
                default_code="workbook_preservation_failed",
                disposition="hard_block" if field_name == "hard_issues" else "repair",
            )

    if not bool(attempt.input_unchanged):
        add(
            {
                "code": "staged_input_mutated",
                "message": "The generated script changed a staged public input.",
                "directly_observed": True,
            },
            source=EvidenceSource.SYSTEM_SAFETY,
            default_scope="input_output_isolation",
            default_code="staged_input_mutated",
            disposition="hard_block",
        )

    candidate_validation = getattr(attempt, "candidate_probe_validation", {})
    candidate_failure = (
        candidate_validation.get("submission_failure")
        if isinstance(candidate_validation, dict)
        else None
    )
    if isinstance(candidate_failure, dict):
        add(
            {
                "code": "candidate_submission_rejected",
                "message": str(candidate_failure.get("message") or ""),
                "stage": candidate_failure.get("stage"),
                "type": candidate_failure.get("type"),
                "affected_cells": list(candidate_failure.get("affected_cells") or [])[:12],
                "directly_observed": True,
            },
            source=EvidenceSource.SYSTEM_SAFETY,
            default_scope="completion_action",
            default_code="candidate_submission_rejected",
            disposition="hard_block",
        )

    deduplicated: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for failure in failures:
        key = (
            str(failure.get("source") or ""),
            str(failure.get("code") or ""),
            str(failure.get("repair_scope") or ""),
        )
        if key in seen:
            continue
        seen.add(key)
        deduplicated.append(failure)
    return deduplicated


def _repair_target(failures: list[dict[str, Any]]) -> dict[str, Any]:
    scopes = _dedupe(
        [str(item.get("repair_scope") or "").strip() for item in failures]
    )
    codes = _dedupe([str(item.get("code") or "").strip() for item in failures])
    regenerate_codes = {
        "empty_solution_script",
        "missing_solution_script",
        "future_intent_solution_script",
    }
    return {
        "schema_version": "dataflow.processing.evidence_repair_target.v1",
        "repair_allowed": bool(failures),
        "failure_codes": codes,
        "repair_scopes": scopes,
        "strategy": (
            "regenerate_complete_script"
            if regenerate_codes.intersection(codes)
            else "bounded_repair_preserve_verified_evidence"
        ),
        "instruction": (
            "Repair only the listed observed or model-grounded failures. Preserve every earlier "
            "artifact fact that still passes and do not broaden targets from a heuristic diagnostic. "
            "Use the optional typed operation graph only when the task genuinely benefits from "
            "explicit multi-stage planning; it is not required for a complete script repair."
        ),
        "forbidden_runtime_inputs": [
            "gold answers",
            "evaluator diffs",
            "expected values",
            "identifier-specific fallbacks",
            "heuristic findings presented as facts",
        ],
    }


def build_evidence_repair_context(
    attempt: Any,
    *,
    task_objective: str,
    workspace_manifest: list[dict[str, Any]],
    workbook_task_contract: dict[str, Any],
    data_profiling: dict[str, Any],
    previous_code: str,
    locate_failure: Callable[[str, str], dict[str, Any]],
) -> dict[str, Any]:
    """Build the next-session repair packet without heuristic semantics."""

    execution = attempt.execution_result if isinstance(attempt.execution_result, dict) else {}
    stderr_text = str(execution.get("stderr") or "")
    failures = collect_repair_failures(attempt)
    candidate_validation = getattr(attempt, "candidate_probe_validation", {})
    candidate_failure = (
        candidate_validation.get("submission_failure")
        if isinstance(candidate_validation, dict)
        else None
    )
    return {
        "schema_version": "dataflow.processing.evidence_repair_context.v1",
        "execution_error": stderr_text[:6000],
        "failure_trace": locate_failure(previous_code, stderr_text),
        "repair_target": _repair_target(failures),
        "public_feedback": {"failure_codes": failures},
        "operation_graph_validation": dict(attempt.operation_graph_validation or {}),
        "plan_conformance_repair_issues": list(
            (attempt.plan_conformance_report or {}).get("repair_issues") or []
        ),
        "formula_validation": {
            "hard_issues": list(
                (attempt.formula_validation_report or {}).get("hard_issues") or []
            ),
            "repair_issues": list(
                (attempt.formula_validation_report or {}).get("repair_issues") or []
            ),
        },
        "workbook_artifact_diff": dict(
            getattr(attempt, "workbook_artifact_diff_report", {}) or {}
        ),
        "candidate_submission_failure": (
            dict(candidate_failure) if isinstance(candidate_failure, dict) else None
        ),
        # Public repair context contains facts that help the model repair its
        # script.  Content hashes are identity/audit material, not workbook
        # evidence; keeping them here used tokens and invited the model to
        # treat an implementation fingerprint as a semantic clue.
        "public_evidence": {
            "workbook_task_contract_present": bool(workbook_task_contract),
            "data_profile_schema_version": str(data_profiling.get("schema_version") or ""),
        },
        "private_audit": {
            "objective_sha256": hashlib.sha256(task_objective.encode("utf-8")).hexdigest(),
            "inputs": [
                {
                    "name": Path(str(item.get("workspace_path") or "")).name,
                    "sha256": str(item.get("sha256") or ""),
                }
                for item in workspace_manifest
                if isinstance(item, dict)
            ],
            "previous_candidate_artifact_hashes": dict(attempt.artifact_hashes),
        },
        "previous_candidate": {
            "attempt_index": attempt.attempt_index,
            "payload_summary": attempt.payload_summary,
            "accepted_for_runtime": attempt.accepted_for_runtime,
        },
        "previous_code_excerpt": previous_code[:16000],
        "policy": [
            "execution facts and observed artifact diffs may reject a candidate",
            "exact public text and inspected schema may bind a target",
            "model graph mismatches request a bounded repair",
            "heuristic diagnostics and historical lessons are excluded",
        ],
    }


def build_evidence_repair_preview(repair_context: dict[str, Any]) -> dict[str, Any]:
    failures = (
        repair_context.get("public_feedback", {}).get("failure_codes", [])
        if isinstance(repair_context.get("public_feedback"), dict)
        else []
    )
    formula = (
        repair_context.get("formula_validation")
        if isinstance(repair_context.get("formula_validation"), dict)
        else {}
    )
    return {
        "schema_version": "dataflow.processing.evidence_repair_preview.v1",
        "repair_target": (
            repair_context.get("repair_target")
            if isinstance(repair_context.get("repair_target"), dict)
            else {}
        ),
        "failure_codes": [
            {
                "source": item.get("source") or "",
                "code": item.get("code") or "",
                "repair_scope": item.get("repair_scope") or "",
                "runtime_disposition": item.get("runtime_disposition") or "",
            }
            for item in failures
            if isinstance(item, dict)
        ],
        "operation_graph_issue_count": len(
            (repair_context.get("operation_graph_validation") or {}).get("issues") or []
        ),
        "formula_issue_count": sum(
            len(formula.get(field) or []) for field in ("hard_issues", "repair_issues")
        ),
        "runtime_boundary": [
            "preview contains only public evidence and prior-candidate facts",
            "heuristic classifiers, historical lessons, evaluator data, and gold data are excluded",
        ],
    }
