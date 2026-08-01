"""Stable validation summary over the detailed runtime reports."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable

from processing_sdk_cc.internal.runtime.standalone_runner import AttemptResult, StandaloneRunResult
from processing_sdk_cc.v2.contracts import ValidationSummary


def _selected_attempt(result: StandaloneRunResult) -> AttemptResult | None:
    if result.selected_attempt is not None:
        for attempt in result.attempts:
            if attempt.attempt_index == result.selected_attempt:
                return attempt
    return result.attempts[-1] if result.attempts else None


def _issue_codes(report: dict[str, Any], fields: Iterable[str]) -> list[str]:
    codes: list[str] = []
    for field in fields:
        values = report.get(field) or []
        if isinstance(values, dict):
            values = [values]
        for value in values if isinstance(values, list) else []:
            if isinstance(value, dict):
                code = str(value.get("code") or value.get("kind") or "").strip()
            else:
                code = str(value).strip()
            if code:
                codes.append(code)
    return codes


def _artifact_paths(attempt: AttemptResult | None) -> tuple[str, ...]:
    if attempt is None:
        return ()
    execution = attempt.execution_result if isinstance(attempt.execution_result, dict) else {}
    candidates = (
        execution.get("processed_files")
        or execution.get("output_files")
        or execution.get("artifacts")
        or []
    )
    if isinstance(candidates, str):
        candidates = [candidates]
    return tuple(dict.fromkeys(str(item) for item in candidates if str(item).strip()))


def summarize_validation(result: StandaloneRunResult) -> ValidationSummary:
    """Summarize rejection evidence without changing the selected artifact."""

    attempt = _selected_attempt(result)
    blocking_codes: list[str] = []
    advisory_codes: list[str] = []
    if attempt is not None:
        blocking_codes.extend(_issue_codes(attempt.hygiene_report, ("blocking_issues",)))
        advisory_codes.extend(_issue_codes(attempt.hygiene_report, ("issues", "warnings")))
        blocking_codes.extend(_issue_codes(attempt.semantic_risk_report, ("blocking_issues",)))
        advisory_codes.extend(
            _issue_codes(attempt.semantic_risk_report, ("advisory_public_failures", "warnings"))
        )
        blocking_codes.extend(_issue_codes(attempt.workbook_evidence_report, ("blocking_issues",)))
        advisory_codes.extend(_issue_codes(attempt.workbook_evidence_report, ("issues", "warnings")))
        blocking_codes.extend(_issue_codes(attempt.plan_conformance_report, ("blocking_issues",)))
        advisory_codes.extend(_issue_codes(attempt.plan_conformance_report, ("issues", "warnings")))
    report_paths = {
        "transcript": result.transcript_path,
        "public_profile": result.public_profile_path,
        "tabular_ir": result.tabular_ir_path,
        "optimizer_plan": result.optimizer_plan_path,
        "schema_plan": result.schema_plan_path,
        "incremental_execution": result.incremental_execution_path,
    }
    return ValidationSummary(
        runtime_accepted=result.success,
        selected_attempt=result.selected_attempt,
        attempt_count=len(result.attempts),
        repair_attempt_count=max(0, len(result.attempts) - 1),
        blocking_issue_codes=tuple(dict.fromkeys(blocking_codes)),
        advisory_issue_codes=tuple(dict.fromkeys(advisory_codes)),
        artifact_paths=_artifact_paths(attempt),
        report_paths={key: str(Path(value)) for key, value in report_paths.items() if value},
    )
