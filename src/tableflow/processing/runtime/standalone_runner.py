from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import shutil
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import pandas as pd

from ..config import ProcessingClaudeSDKConfig, normalize_public_finalizer_mode
from ..sandbox.python_runner import PythonExecutionResult, run_solution_script
from ..hygiene import review_generated_script
from .config import SDKProcessingConfig
from .candidate_selector import select_best_candidate, candidate_diversity_params
from .public_candidate_selector import (
    CandidateOrigin,
    EvidenceClaim,
    EvidenceConfidence,
    EvidenceDimension,
    EvidenceStatus,
    PublicCandidate,
    PublicExecutionEvidence,
    PublicSelectionDecision,
    PublicTaskEvidence,
    SelectionStatus,
    select_public_candidate,
)
from .execution_tracer import locate_failure_block, analyze_script_structure
from ..memory.experience_replay import build_experience_replay, summarize_experience_replay
from .models import SDKProcessingPayload
from .incremental_execution import run_incremental_pipeline
from ..prompts.system_prompts import detect_task_features
from .memory_attribution import build_runtime_memory_attribution
from .memory_snapshot import build_memory_snapshot
from ..agents.orchestrator import SDKProcessingArtifacts, _provider_runtime_budget_snapshot, run_processing_orchestrator
from .pre_final_lesson_guard import review_pre_final_lesson_guard
from .plan_guard import review_plan_conformance
from .public_profile import build_public_profile, profile_csv
from .reflection_router import build_reflection_context
from .script_output_guard import data_only_workbook_save_issues, looks_like_future_intent_output
from ..memory.script_replay import find_script_replay
from .correctness_refiner import build_refinement_plan, load_output_df
from .semantic_risk import build_offline_repair_hints, review_semantic_risk
from .tabular_ir import build_tabular_ir
from .tabular_optimizer import build_tabular_optimizer_plan
from .workbook_evidence import review_workbook_output_evidence
from .workbook_sheet_roles import compact_sheet_role_report, isolate_workbook_sheet_values


logger = logging.getLogger(__name__)


@dataclass
class AttemptResult:
    attempt_index: int
    payload_summary: str
    script_path: str
    hygiene_report: dict[str, Any]
    execution_result: dict[str, Any]
    finalizer_reports: list[dict[str, Any]] = field(default_factory=list)
    semantic_risk_report: dict[str, Any] = field(default_factory=dict)
    workbook_evidence_report: dict[str, Any] = field(default_factory=dict)
    reflection_report: dict[str, Any] = field(default_factory=dict)
    payload_parse_reports: list[dict[str, Any]] = field(default_factory=list)
    plan_conformance_report: dict[str, Any] = field(default_factory=dict)
    artifact_hashes: dict[str, str] = field(default_factory=dict)
    next_repair_context_preview: dict[str, Any] = field(default_factory=dict)
    accepted_for_runtime: bool = False
    candidate_origin: str = ""
    candidate_output_dir: str = ""


@dataclass
class StandaloneRunResult:
    task_id: str
    run_dir: str
    attempts: list[AttemptResult]
    success: bool
    selected_attempt: int | None
    sdk_usage: dict[str, Any]
    transcript_path: str
    memory_snapshot: dict[str, Any] = field(default_factory=dict)
    experience_replay_summary: dict[str, Any] = field(default_factory=dict)
    memory_attribution: dict[str, Any] = field(default_factory=dict)
    tabular_ir_path: str = ""
    optimizer_plan_path: str = ""
    schema_plan_path: str = ""
    public_profile_path: str = ""
    sheet_role_report_path: str = ""
    node_model_manifest: dict[str, Any] = field(default_factory=dict)
    incremental_execution_path: str = ""
    incremental_execution_used: bool = False
    dual_candidate_selection: dict[str, Any] = field(default_factory=dict)
    latency_breakdown: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "run_dir": self.run_dir,
            "attempts": [asdict(attempt) for attempt in self.attempts],
            "success": self.success,
            "selected_attempt": self.selected_attempt,
            "sdk_usage": self.sdk_usage,
            "transcript_path": self.transcript_path,
            "memory_snapshot": self.memory_snapshot,
            "experience_replay_summary": self.experience_replay_summary,
            "memory_attribution": self.memory_attribution,
            "tabular_ir_path": self.tabular_ir_path,
            "optimizer_plan_path": self.optimizer_plan_path,
            "schema_plan_path": self.schema_plan_path,
            "public_profile_path": self.public_profile_path,
            "sheet_role_report_path": self.sheet_role_report_path,
            "node_model_manifest": self.node_model_manifest,
            "incremental_execution_path": self.incremental_execution_path,
            "incremental_execution_used": self.incremental_execution_used,
            "dual_candidate_selection": self.dual_candidate_selection,
            "latency_breakdown": self.latency_breakdown,
        }


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_text_safely(path: str | Path) -> str:
    try:
        return Path(path).read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return ""


def _copy_inputs(
    input_paths: list[Path],
    workspace_dir: Path,
    *,
    task_objective: str = "",
    isolation_report_path: Path | None = None,
) -> list[dict[str, Any]]:
    workspace_dir.mkdir(parents=True, exist_ok=True)
    manifest: list[dict[str, Any]] = []
    reports: list[dict[str, Any]] = []
    for index, source in enumerate(input_paths, start=1):
        source_path = Path(source)
        local_name = source_path.name
        target = workspace_dir / local_name
        if target.exists():
            target = workspace_dir / f"input{index}{source_path.suffix}"
            local_name = target.name
        shutil.copy2(source_path, target)
        try:
            role_report = isolate_workbook_sheet_values(target, task_objective=task_objective)
        except Exception:
            target.unlink(missing_ok=True)
            raise
        compact_role_report = compact_sheet_role_report(role_report)
        reports.append(
            {
                "input_index": index,
                "local_name": local_name,
                **role_report,
            }
        )
        manifest.append(
            {
                "input_index": index,
                "source_path": str(source_path),
                "workspace_path": str(target),
                "local_name": local_name,
                "suffix": source_path.suffix.lower(),
                "sha256": _sha256_file(target),
                "sheet_role_policy": compact_role_report,
            }
        )
    if isolation_report_path is not None:
        _write_json(
            isolation_report_path,
            {
                "schema_version": "dataflow.runtime_sheet_role_isolation_report.v1",
                "policy": "public_sheet_names_and_task_text_only",
                "evaluation_artifacts_used": False,
                "inputs": reports,
            },
        )
    return manifest


def _profile_csv(path: Path) -> dict[str, Any]:
    return profile_csv(path)


def _build_public_profile(
    manifest: list[dict[str, Any]],
    task_objective: str = "",
) -> dict[str, Any]:
    return build_public_profile(manifest, task_objective=task_objective)


def _manifest_has_isolated_workbook(manifest: list[dict[str, Any]]) -> bool:
    return any(
        isinstance(item.get("sheet_role_policy"), dict)
        and bool(item.get("sheet_role_policy", {}).get("applied"))
        for item in manifest
    )


def _select_runtime_public_profile(
    manifest: list[dict[str, Any]],
    *,
    task_objective: str,
    provided_profile: dict[str, Any] | None,
) -> dict[str, Any]:
    if not _manifest_has_isolated_workbook(manifest):
        return provided_profile or _build_public_profile(manifest, task_objective)
    profile = _build_public_profile(manifest, task_objective)
    profile.setdefault("profile_policy", {}).update(
        {
            "runtime_profile_source": "staged_sheet_role_isolated_inputs",
            "provided_profile_ignored_for_isolation": bool(provided_profile),
        }
    )
    return profile


def _find_artifacts(output_dir: Path) -> list[Path]:
    return [path for path in output_dir.rglob("*") if path.is_file()]


def _artifact_hashes(output_dir: Path) -> dict[str, str]:
    return {str(path): _sha256_file(path) for path in _find_artifacts(output_dir)}


def _runtime_accepts(
    execution: PythonExecutionResult, output_dir: Path, *, expected_csv_name: str = "gt.csv"
) -> bool:
    if not execution.ok:
        return False
    artifacts = _find_artifacts(output_dir)
    return any(path.name == expected_csv_name for path in artifacts) or any(
        path.suffix.lower() in {".xlsx", ".xlsm"} for path in artifacts
    )


def _workbook_evidence_valid(workbook_evidence_report: dict[str, Any]) -> bool:
    if not workbook_evidence_report:
        return True
    if workbook_evidence_report.get("applies"):
        if workbook_evidence_report.get("valid") is not True:
            return False
        if workbook_evidence_report.get("blocking_issues"):
            return False
    for check in workbook_evidence_report.get("public_semantic_checks") or []:
        if not isinstance(check, dict):
            continue
        if check.get("applies") and check.get("valid") is False and check.get("blocking_issues"):
            return False
    return True


def _output_artifact_contract_report(
    *,
    execution: PythonExecutionResult,
    output_dir: Path,
    modality: str,
    expected_csv_name: str = "gt.csv",
) -> dict[str, Any]:
    artifacts = _find_artifacts(output_dir)
    artifact_names = [path.name for path in artifacts]
    has_expected_csv = any(path.name == expected_csv_name for path in artifacts)
    has_workbook = any(path.suffix.lower() in {".xlsx", ".xlsm"} for path in artifacts)
    accepted_patterns = [expected_csv_name, "*.xlsx", "*.xlsm"]
    expected_primary = "workbook artifact (.xlsx/.xlsm)" if modality == "xlsx" else expected_csv_name
    if not execution.ok:
        return {
            "schema_version": "dataflow.sdk_output_artifact_contract.v1",
            "status": "skipped",
            "reason": "execution_failed_before_output_contract",
            "execution_returncode": execution.returncode,
            "expected_primary": expected_primary,
            "observed_artifacts": artifact_names,
        }
    if has_expected_csv or has_workbook:
        return {
            "schema_version": "dataflow.sdk_output_artifact_contract.v1",
            "status": "passed",
            "expected_primary": expected_primary,
            "accepted_patterns": accepted_patterns,
            "observed_artifacts": artifact_names,
        }
    return {
        "schema_version": "dataflow.sdk_output_artifact_contract.v1",
        "status": "fail",
        "code": "missing_output_artifact",
        "message": (
            "The generated script exited successfully but did not write a runtime-acceptable "
            "output artifact under --output_path_dir."
        ),
        "severity": "blocking",
        "repair_scope": "output_path",
        "expected_primary": expected_primary,
        "accepted_patterns": accepted_patterns,
        "observed_artifacts": artifact_names,
        "execution_returncode": execution.returncode,
    }


def _pre_execution_script_guard(
    script_path: str | Path,
    *,
    task_objective: str = "",
    tabular_ir: dict[str, Any] | None = None,
    workbook_task_contract: dict[str, Any] | None = None,
) -> dict[str, Any]:
    script = Path(script_path)
    issues: list[dict[str, Any]] = []
    if not script.exists():
        issues.append(
            {
                "code": "missing_solution_script",
                "message": "Generated solution script file does not exist before execution.",
                "severity": "blocking",
                "repair_scope": "code_writer_regenerate_script",
            }
        )
    else:
        text = script.read_text(encoding="utf-8", errors="ignore")
        if not text.strip():
            issues.append(
                {
                    "code": "empty_solution_script",
                    "message": "Generated solution script is empty or whitespace-only before execution.",
                    "severity": "blocking",
                    "repair_scope": "code_writer_regenerate_script",
                }
            )
        elif looks_like_future_intent_output(text):
            issues.append(
                {
                    "code": "future_intent_solution_script",
                    "message": (
                        "Generated solution is plan-only or future-intent prose instead of a complete "
                        "runnable Python script."
                    ),
                    "severity": "blocking",
                    "repair_scope": "code_writer_regenerate_script",
                    "detected_signal": "future_intent_without_script_structure",
                }
            )
        else:
            issues.extend(
                data_only_workbook_save_issues(
                    text,
                    task_objective=task_objective,
                    tabular_ir=tabular_ir,
                    workbook_task_contract=workbook_task_contract,
                )
            )
    return {
        "schema_version": "dataflow.sdk_pre_execution_script_guard.v1",
        "valid": not issues,
        "issues": issues,
        "policy": (
            "block execution of missing, blank, plan-only, or formula-destructive workbook scripts "
            "and route to bounded repair"
        ),
    }


def _merge_pre_execution_guards(
    *,
    script_structure_guard: dict[str, Any],
    pre_final_lesson_guard: dict[str, Any],
    plan_conformance_guard: dict[str, Any] | None = None,
) -> dict[str, Any]:
    plan_guard = plan_conformance_guard if isinstance(plan_conformance_guard, dict) else {}
    if pre_final_lesson_guard.get("valid") is True and plan_guard.get("valid", True) is True:
        return script_structure_guard
    issues = list(script_structure_guard.get("issues") or [])
    for issue in pre_final_lesson_guard.get("issues") or []:
        if not isinstance(issue, dict):
            continue
        issues.append(
            {
                "code": issue.get("code") or "pre_final_lesson_guard_block",
                "message": issue.get("message") or "",
                "severity": issue.get("severity") or "blocking",
                "repair_scope": issue.get("repair_scope") or "generated_code",
                "source": "pre_final_lesson_guard",
                "lesson_id": issue.get("lesson_id") or "",
            }
        )
    for issue in plan_guard.get("issues") or []:
        if not isinstance(issue, dict):
            continue
        merged = dict(issue)
        merged.setdefault("code", "tabular_optimizer_plan_guard_block")
        merged.setdefault("message", "Generated code contradicts the public tabular optimizer plan.")
        merged.setdefault("severity", "blocking")
        merged.setdefault("repair_scope", "operation_plan_and_code_lowering")
        merged["source"] = "tabular_optimizer_plan_guard"
        issues.append(merged)
    return {
        "schema_version": "dataflow.sdk_pre_execution_script_guard.v1",
        "valid": not issues,
        "issues": issues,
        "component_reports": {
            "script_structure_guard": script_structure_guard,
            "pre_final_lesson_guard": pre_final_lesson_guard,
            "plan_conformance_guard": plan_guard,
        },
        "policy": (
            "block execution when the generated script is structurally invalid, contradicts "
            "a high-confidence selected lesson, omits a critical IR operator, or risks an "
            "unguarded high-cardinality materialization"
        ),
    }


def _blocked_execution_result(
    *,
    script_path: str | Path,
    input_dir: str | Path,
    output_dir: str | Path,
    guard_report: dict[str, Any],
) -> PythonExecutionResult:
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    command = [
        sys.executable,
        str(Path(script_path).resolve()),
        "--input",
        str(Path(input_dir).resolve()),
        "--output_path_dir",
        str(output.resolve()),
    ]
    issue_codes = [
        str(issue.get("code") or "pre_execution_script_guard_block")
        for issue in guard_report.get("issues", [])
        if isinstance(issue, dict)
    ]
    return PythonExecutionResult(
        returncode=2,
        stdout="",
        stderr="[pre_execution_script_guard] blocked execution: " + ", ".join(issue_codes),
        command=command,
        output_files=[],
    )


def _reflection_broadness_report(reflection_report: dict[str, Any]) -> dict[str, Any]:
    selected_skills = ((reflection_report.get("selected_skills") or {}).get("selected_skills") or [])
    selected_lessons = reflection_report.get("selected_lessons") or []
    repair_scopes = (reflection_report.get("bounded_repair_plan") or {}).get("repair_scopes") or []
    failure_families = reflection_report.get("failure_families") or []
    selected_skill_count = len(selected_skills) if isinstance(selected_skills, list) else 0
    selected_lesson_count = len(selected_lessons) if isinstance(selected_lessons, list) else 0
    repair_scope_count = len(repair_scopes) if isinstance(repair_scopes, list) else 0
    failure_family_count = len(failure_families) if isinstance(failure_families, (list, tuple)) else 0
    thresholds = {
        "max_failure_family_count": 4,
        "max_selected_skill_count": 4,
        "max_selected_lesson_count": 4,
        "max_repair_scope_count": 8,
    }
    violations = []
    if failure_family_count > thresholds["max_failure_family_count"]:
        violations.append("too_many_failure_families")
    if selected_skill_count > thresholds["max_selected_skill_count"]:
        violations.append("too_many_selected_skills")
    if selected_lesson_count > thresholds["max_selected_lesson_count"]:
        violations.append("too_many_selected_lessons")
    if repair_scope_count > thresholds["max_repair_scope_count"]:
        violations.append("too_many_repair_scopes")
    return {
        "schema_version": "dataflow.sdk_reflection_broadness.v1",
        "valid": not violations,
        "violations": violations,
        "thresholds": thresholds,
        "counts": {
            "failure_family_count": failure_family_count,
            "selected_skill_count": selected_skill_count,
            "selected_lesson_count": selected_lesson_count,
            "repair_scope_count": repair_scope_count,
        },
        "policy": "accepted runtime attempts cannot rely on overbroad lesson/skill replay",
    }


def _reflection_acceptance_guard(
    *,
    accepted_before_reflection_guard: bool,
    reflection_report: dict[str, Any],
    reflection_broadness_report: dict[str, Any],
) -> dict[str, Any]:
    stop_reasons = [
        str(item).strip()
        for item in reflection_report.get("stop_reasons", [])
        if str(item).strip()
    ]
    blocking_stop_reasons = sorted(set(stop_reasons))
    return {
        "accepted_before_reflection_guard": bool(accepted_before_reflection_guard),
        "accepted_after_reflection_guard": bool(
            accepted_before_reflection_guard
            and reflection_broadness_report.get("valid") is True
            and not blocking_stop_reasons
        ),
        "reflection_broadness_valid": reflection_broadness_report.get("valid") is True,
        "blocking_stop_reasons": blocking_stop_reasons,
        "policy": "accepted runtime attempts require compact reflection and no reflection stop reasons",
    }


def _provider_runtime_error_attempt(attempt: AttemptResult) -> bool:
    summary = str(attempt.payload_summary or "").lower()
    execution_result = attempt.execution_result or {}
    stderr = str(execution_result.get("stderr") or "").lower()
    returncode = execution_result.get("returncode")
    stop_reasons = {
        str(item).strip()
        for item in (attempt.reflection_report or {}).get("stop_reasons", [])
        if str(item).strip()
    }
    failure_families = {
        str(item).strip()
        for item in (attempt.reflection_report or {}).get("failure_families", [])
        if str(item).strip()
    }
    return (
        returncode in {124, "124", 124.0, "124.0"}
        or "timed out" in stderr
        or "timeout" in stderr
        or "provider/runtime error before final script" in summary
        or "provider query timed out" in summary
        or "api error" in summary
        or "failed to authenticate" in summary
        or "token quota" in summary
        or "quota is not enough" in summary
        or "insufficient quota" in summary
        or "provider query timed out" in stderr
        or "api error" in stderr
        or "failed to authenticate" in stderr
        or "token quota" in stderr
        or "quota is not enough" in stderr
        or "insufficient quota" in stderr
        or "provider_error" in failure_families
        or "provider_runtime_error_retry_later" in stop_reasons
        or "provider_timeout" in stop_reasons
    )


def _provider_runtime_error_extra_attempt_budget() -> int:
    try:
        return max(0, int(os.getenv("DF_PROCESSING_SDK_PROVIDER_ERROR_EXTRA_ATTEMPTS", "3")))
    except ValueError:
        return 1


def _infer_run_modality(manifest: list[dict[str, Any]], task_objective: str) -> str:
    suffixes = {str(item.get("suffix") or "").lower() for item in manifest}
    lowered = (task_objective or "").lower()
    if suffixes & {".xlsx", ".xlsm", ".xls"} or any(
        token in lowered for token in ("workbook", "worksheet", "sheet", "cell", "formula")
    ):
        return "xlsx"
    return "csv"


def _public_evidence_for_run(
    manifest: list[dict[str, Any]],
    task_objective: str,
    workbook_task_contract: dict[str, Any],
    profile: dict[str, Any],
) -> set[str]:
    lowered = (task_objective or "").lower()
    evidence: set[str] = set()
    csv_count = sum(1 for item in manifest if str(item.get("suffix") or "").lower() in {".csv", ".tsv"})
    workbook_count = sum(1 for item in manifest if str(item.get("suffix") or "").lower() in {".xlsx", ".xlsm", ".xls"})
    if csv_count >= 1:
        evidence.update({"left table", "output schema", "requested output columns"})
    if csv_count >= 2:
        evidence.add("right table")
    if csv_count >= 2 and any(token in lowered for token in ("join", "merge", "match", "lookup", "corresponding")):
        evidence.add("candidate join keys")
    if any(token in lowered for token in ("group", "aggregate", "average", "mean", "sum", "count", "pivot")):
        evidence.update({"group keys", "aggregation functions"})
    if workbook_count or _infer_run_modality(manifest, task_objective) == "xlsx":
        evidence.update({"target range", "target cell"})
    if _has_public_workbook_target_range(workbook_task_contract):
        evidence.add("target range")
    if "formula" in lowered or "formulas" in lowered:
        evidence.add("formula cells")
    if profile:
        evidence.add("public profile")
    return evidence


def _has_public_workbook_target_range(workbook_task_contract: dict[str, Any]) -> bool:
    contract = workbook_task_contract.get("task_contract") if isinstance(workbook_task_contract, dict) else None
    candidates = [workbook_task_contract, contract] if isinstance(contract, dict) else [workbook_task_contract]
    for payload in candidates:
        if not isinstance(payload, dict):
            continue
        constraints = payload.get("excel_range_constraints")
        if not isinstance(constraints, dict):
            continue
        ranges = constraints.get("public_target_ranges")
        if isinstance(ranges, list) and ranges:
            return True
    return False


def _sdk_config(config: ProcessingClaudeSDKConfig) -> SDKProcessingConfig:
    env_enabled = lambda name, default="0": os.getenv(name, default).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
        "enabled",
    }
    return SDKProcessingConfig(
        model_name=config.model_name,
        fallback_model=config.fallback_model,
        analysis_model=config.analysis_model,
        fast_model=config.fast_model,
        node_model_routing=config.node_model_routing,
        max_turns=config.max_turns,
        subagent_max_turns=config.subagent_max_turns,
        repair_rounds=config.repair_rounds,
        effort=config.effort,
        thinking_enabled=config.thinking_enabled,
        max_thinking_tokens=config.max_thinking_tokens,
        bare_mode=env_enabled("DF_PROCESSING_SDK_BARE_MODE", "1"),
        isolate_claude_config=env_enabled("DF_PROCESSING_SDK_ISOLATE_CONFIG", "1"),
        short_context_mode=env_enabled("DF_PROCESSING_SDK_SHORT_CONTEXT"),
        execution_timeout_sec=config.execution_timeout_sec,
        explicit_subagent_prepass=config.explicit_subagent_prepass,
    )


def _dual_candidate_mode(value: str) -> str:
    normalized = str(value or "off").strip().lower()
    return normalized if normalized in {"off", "auto", "always"} else "off"


def _plan_operations(tabular_ir: dict[str, Any]) -> tuple[str, ...]:
    operations: list[str] = []
    for node in tabular_ir.get("nodes") or []:
        if not isinstance(node, dict):
            continue
        values = [node.get("primary_operation"), *(node.get("operations") or [])]
        for value in values:
            operation = str(value or "").strip().lower()
            if operation and operation not in operations:
                operations.append(operation)
    return tuple(operations)


def _has_incremental_repair(incremental_report: dict[str, Any]) -> bool:
    for step in incremental_report.get("steps") or []:
        if isinstance(step, dict) and len(step.get("attempts") or []) > 1:
            return True
    return False


def _has_unknown_critical_evidence(value: Any) -> bool:
    critical = {"rowset", "cardinality", "aggregation", "lineage", "workbook_preservation"}
    if isinstance(value, dict):
        dimension = str(value.get("dimension") or value.get("kind") or "").strip().lower()
        status = str(value.get("status") or value.get("evidence_status") or "").strip().lower()
        if dimension in critical and status == "unknown":
            return True
        return any(_has_unknown_critical_evidence(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_has_unknown_critical_evidence(item) for item in value)
    return False


def _dual_candidate_trigger(
    *,
    mode: str,
    tabular_ir: dict[str, Any],
    optimizer_plan: dict[str, Any],
    incremental_report: dict[str, Any],
) -> tuple[bool, list[str]]:
    normalized_mode = _dual_candidate_mode(mode)
    if normalized_mode == "off":
        return False, []
    if normalized_mode == "always":
        return True, ["mode_always"]

    reasons: list[str] = []
    nodes = [node for node in tabular_ir.get("nodes") or [] if isinstance(node, dict)]
    operations = set(_plan_operations(tabular_ir))
    for node in nodes:
        operation = str(node.get("primary_operation") or "").lower()
        cardinality = str(node.get("cardinality_expectation") or "").lower()
        if operation in {"join", "merge"} and cardinality in {"", "unknown", "many_to_many", "expands"}:
            reasons.append("join_cardinality")
        if len(node.get("dependencies") or []) > 1:
            reasons.append("branch_reconvergence")
    if {"aggregate", "pivot"}.issubset(operations):
        reasons.append("aggregate_and_pivot")
    for node in optimizer_plan.get("logical_plan") or []:
        if not isinstance(node, dict):
            continue
        status = str(node.get("status") or "").lower()
        risk = node.get("risk") if isinstance(node.get("risk"), dict) else {}
        if status in {"unresolved", "unknown", "needs_public_key_evidence", "needs_public_entity_key_evidence"}:
            reasons.append("plan_unresolved")
        if str(risk.get("level") or "").lower() == "unknown":
            reasons.append("plan_unresolved")
    if _has_incremental_repair(incremental_report):
        reasons.append("incremental_repair")
    if _has_unknown_critical_evidence(incremental_report):
        reasons.append("critical_evidence_unknown")
    return bool(reasons), _dedupe(reasons)


def _public_task_evidence(
    *,
    manifest: list[dict[str, Any]],
    task_objective: str,
    workbook_task_contract: dict[str, Any],
    tabular_ir: dict[str, Any],
    optimizer_plan: dict[str, Any],
) -> PublicTaskEvidence:
    operations = _plan_operations(tabular_ir)
    lowered = str(task_objective or "").lower()
    schema_plan = optimizer_plan.get("schema_plan") if isinstance(optimizer_plan.get("schema_plan"), dict) else {}
    return PublicTaskEvidence(
        modality=_infer_run_modality(manifest, task_objective),
        operations=operations,
        explicit_output_schema=bool(schema_plan) or "column" in lowered or "schema" in lowered,
        explicit_rowset_contract=any(token in lowered for token in ("retain", "only", "rows", "records", "filter")),
        explicit_cardinality_contract=any(item in operations for item in ("join", "merge")),
        explicit_value_constraints=any(token in lowered for token in ("must", "replace", "map", "formula")),
        explicit_ordering=any(token in lowered for token in ("sort", "order", "rank", "top")),
        workbook_target_range=_has_public_workbook_target_range(workbook_task_contract),
        preserve_workbook_outside_target=bool(workbook_task_contract),
    )


def _evidence_claim(
    dimension: EvidenceDimension,
    status: EvidenceStatus,
    *,
    source: str,
    code: str = "",
    confidence: EvidenceConfidence = EvidenceConfidence.MEDIUM,
    blocking: bool = False,
) -> EvidenceClaim:
    return EvidenceClaim(
        dimension=dimension,
        status=status,
        confidence=confidence,
        source=source,
        code=code,
        blocking=blocking,
    )


def _attempt_output_fingerprint(attempt: AttemptResult) -> str:
    hashes = sorted(str(value) for value in (attempt.artifact_hashes or {}).values() if str(value))
    if not hashes:
        return ""
    return hashlib.sha256("|".join(hashes).encode("utf-8")).hexdigest()


def _attempt_public_candidate(
    *,
    candidate_id: str,
    origin: CandidateOrigin,
    attempt: AttemptResult,
    task_evidence: PublicTaskEvidence,
    incremental_report: dict[str, Any] | None = None,
) -> PublicCandidate:
    execution_result = attempt.execution_result or {}
    output_files = [Path(path) for path in execution_result.get("output_files") or []]
    output_dir = Path(attempt.candidate_output_dir) if attempt.candidate_output_dir else None
    output_present = bool(output_files)
    output_within_directory = bool(
        output_dir is None
        or all(output_dir.resolve() in path.resolve().parents for path in output_files)
    )
    expected_workbook = task_evidence.modality == "workbook"
    modality_matches = any(
        path.suffix.lower() in {".xlsx", ".xlsm"} if expected_workbook else path.name == "gt.csv"
        for path in output_files
    )
    claims: list[EvidenceClaim] = []
    plan_valid = bool((attempt.plan_conformance_report or {}).get("valid", False))
    claims.append(
        _evidence_claim(
            EvidenceDimension.PLAN_CONFORMANCE,
            EvidenceStatus.PASS if plan_valid else EvidenceStatus.FAIL,
            source="public_plan_conformance_report",
            code="plan_conformance",
            confidence=EvidenceConfidence.HIGH,
            blocking=not plan_valid,
        )
    )
    semantic_report = attempt.semantic_risk_report or {}
    if "valid" in semantic_report:
        semantic_status = EvidenceStatus.PASS if semantic_report.get("valid") else EvidenceStatus.FAIL
        operation_dimensions = {
            "join": (EvidenceDimension.ROWSET, EvidenceDimension.CARDINALITY, EvidenceDimension.LINEAGE),
            "merge": (EvidenceDimension.ROWSET, EvidenceDimension.CARDINALITY, EvidenceDimension.LINEAGE),
            "aggregate": (EvidenceDimension.ROWSET, EvidenceDimension.AGGREGATION),
            "groupby": (EvidenceDimension.ROWSET, EvidenceDimension.AGGREGATION),
            "pivot": (EvidenceDimension.ROWSET, EvidenceDimension.AGGREGATION),
            "sort": (EvidenceDimension.ROWSET, EvidenceDimension.ORDERING),
        }
        dimensions = {EvidenceDimension.SCHEMA}
        for operation in task_evidence.operations:
            dimensions.update(operation_dimensions.get(operation, ()))
        for dimension in dimensions:
            claims.append(
                _evidence_claim(
                    dimension,
                    semantic_status,
                    source="public_semantic_risk_report",
                    code="semantic_risk",
                    blocking=semantic_status is EvidenceStatus.FAIL,
                )
            )
    for report in attempt.finalizer_reports or []:
        if not isinstance(report, dict):
            continue
        status = str(report.get("status") or "").lower()
        if status not in {"passed", "pass", "fail", "failed", "error"}:
            continue
        claims.append(
            _evidence_claim(
                EvidenceDimension.SCHEMA,
                EvidenceStatus.PASS if status in {"passed", "pass"} else EvidenceStatus.FAIL,
                source="public_finalizer_report",
                code="finalizer_contract",
                blocking=status in {"fail", "failed", "error"},
            )
        )
    workbook_report = attempt.workbook_evidence_report or {}
    checks = [item for item in workbook_report.get("public_semantic_checks") or [] if isinstance(item, dict) and item.get("applies")]
    workbook_applies = bool(workbook_report.get("applies") or checks or expected_workbook)
    workbook_valid = _workbook_evidence_valid(workbook_report) and bool(workbook_report or not expected_workbook)
    if workbook_applies:
        top_level_blockers = [
            str(item.get("code") or "")
            for item in workbook_report.get("blocking_issues") or []
            if isinstance(item, dict)
        ]
        claims.append(
            _evidence_claim(
                EvidenceDimension.WORKBOOK_PRESERVATION,
                EvidenceStatus.PASS if workbook_valid else EvidenceStatus.FAIL,
                source="public_workbook_evidence_report",
                code=next((code for code in top_level_blockers if code), "workbook_preservation"),
                confidence=EvidenceConfidence.HIGH,
                blocking=not workbook_valid,
            )
        )
    if origin is CandidateOrigin.INCREMENTAL and isinstance(incremental_report, dict) and incremental_report.get("success"):
        steps = [item for item in incremental_report.get("steps") or [] if isinstance(item, dict)]
        if steps and all(item.get("success") is True for item in steps):
            claims.append(
                _evidence_claim(
                    EvidenceDimension.LINEAGE,
                    EvidenceStatus.PASS,
                    source="public_incremental_checkpoint_report",
                    code="checkpoint_lineage",
                )
            )
    return PublicCandidate(
        candidate_id=candidate_id,
        origin=origin,
        execution=PublicExecutionEvidence(
            execution_ok=execution_result.get("returncode") == 0,
            output_present=output_present,
            output_readable=all(path.is_file() and path.stat().st_size >= 0 for path in output_files),
            output_within_directory=output_within_directory,
            input_unchanged=True,
            modality_matches=modality_matches,
        ),
        claims=tuple(claims),
        output_fingerprint=_attempt_output_fingerprint(attempt),
        plan_conformance_valid=plan_valid,
        semantic_risk_valid=bool(semantic_report.get("valid", False)),
        public_checks_valid=workbook_valid,
    )


def _public_selection_dict(decision: PublicSelectionDecision, *, reasons: list[str]) -> dict[str, Any]:
    return {
        "enabled": True,
        "trigger_reasons": list(reasons),
        "status": decision.status.value,
        "selected_candidate_id": decision.selected_candidate_id,
        "reason": decision.reason,
        "identical_output": decision.identical_output,
        "evaluations": [
            {
                "candidate_id": item.candidate_id,
                "origin": item.origin.value,
                "coverage": item.coverage,
                "support_score": item.support_score,
                "eligible": item.eligible,
                "selectable": item.selectable,
                "hard_rejections": list(item.hard_rejections),
                "unresolved_dimensions": [dimension.value for dimension in item.unresolved_dimensions],
            }
            for item in decision.evaluations
        ],
    }


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


def _dedupe(items: list[str] | tuple[str, ...]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        text = str(item).strip()
        if not text or text in seen:
            continue
        seen.add(text)
        result.append(text)
    return result


def _dedupe_failure_code_dicts(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[tuple[str, str]] = set()
    result: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        key = (str(item.get("source") or ""), str(item.get("code") or ""))
        if key in seen:
            continue
        seen.add(key)
        result.append(item)
    return result


def _public_feedback_from_reports(
    *,
    hygiene_report: dict[str, Any],
    finalizer_reports: list[dict[str, Any]],
) -> dict[str, Any]:
    failure_codes: list[dict[str, Any]] = []
    for issue in hygiene_report.get("issues") or []:
        if not isinstance(issue, dict):
            continue
        if str(issue.get("severity") or "").lower() in {"error", "blocking", "fatal"}:
            failure_codes.append(
                {
                    "code": issue.get("code") or "HYGIENE_BLOCKING_ISSUE",
                    "message": issue.get("message") or "",
                    "source": "code_hygiene",
                    "repair_scope": issue.get("repair_scope") or _repair_scope_for_hygiene_issue(issue),
                    "recommendation": issue.get("recommendation") or "",
                    "evidence": issue.get("evidence") or "",
                    "issue": issue,
                }
            )
    pre_execution_guard = hygiene_report.get("pre_execution_script_guard")
    if isinstance(pre_execution_guard, dict) and pre_execution_guard.get("valid") is not True:
        for issue in pre_execution_guard.get("issues") or []:
            if not isinstance(issue, dict):
                continue
            failure_codes.append(
                {
                    "code": issue.get("code") or "PRE_EXECUTION_SCRIPT_GUARD",
                    "message": issue.get("message") or "",
                    "source": "pre_execution_script_guard",
                    "repair_scope": issue.get("repair_scope") or "",
                    "recommendation": issue.get("recommendation") or "",
                    "issue": issue,
                }
            )
    pre_final_lesson_guard = hygiene_report.get("pre_final_lesson_guard")
    if isinstance(pre_final_lesson_guard, dict) and pre_final_lesson_guard.get("valid") is not True:
        for issue in pre_final_lesson_guard.get("issues") or []:
            if not isinstance(issue, dict):
                continue
            failure_codes.append(
                {
                    "code": issue.get("code") or "PRE_FINAL_LESSON_GUARD",
                    "message": issue.get("message") or "",
                    "source": "pre_final_lesson_guard",
                    "repair_scope": issue.get("repair_scope") or "",
                    "recommendation": issue.get("recommendation") or "",
                    "issue": issue,
                }
            )
    for report in finalizer_reports:
        if not isinstance(report, dict):
            continue
        status = str(report.get("status") or "").lower()
        if status in {"error", "failed", "fail"}:
            failure_codes.append(
                {
                    "code": report.get("code") or report.get("reason") or "FINALIZER_FAILURE",
                    "message": report.get("message") or report.get("reason") or "",
                    "source": "public_finalizer",
                    "report": report,
                }
            )
    return {"failure_codes": failure_codes}


def _repair_scope_for_hygiene_issue(issue: dict[str, Any]) -> str:
    return {
        "unrequested_statistic_integer_narrowing": "numeric_dtype_preservation",
        "concat_readds_existing_columns": "concat_column_lifecycle",
        "concat_without_unique_columns_guard": "concat_column_lifecycle",
        "split_expand_second_column_without_padding": "split_width_alignment",
        "groupby_count_drops_later_sort_columns": "aggregate_output_projection",
        "multi_metric_groupby_pivot_drops_non_pivot_metrics": "pivot_output_projection",
        "missing_stable_sort_for_preserved_prior_sort": "sort_lifecycle",
        "leading_stable_sort_before_preserved_prior_sort": "sort_lifecycle",
    }.get(str(issue.get("code") or ""), "")


def _semantic_failure_feedback(semantic_risk_report: dict[str, Any]) -> dict[str, Any]:
    failure_codes: list[dict[str, Any]] = []
    for issue in semantic_risk_report.get("blocking_issues") or []:
        if not isinstance(issue, dict):
            continue
        code = str(issue.get("code") or "").strip()
        if not code:
            continue
        failure_codes.append(
            {
                "code": code,
                "message": issue.get("message") or "",
                "source": "semantic_risk",
                "issue": issue,
            }
        )
    return {"failure_codes": failure_codes}


def _workbook_failure_feedback(workbook_evidence_report: dict[str, Any]) -> dict[str, Any]:
    failure_codes: list[dict[str, Any]] = []
    report_groups = [workbook_evidence_report]
    report_groups.extend(
        item
        for item in (workbook_evidence_report.get("public_semantic_checks") or [])
        if isinstance(item, dict)
    )
    for report in report_groups:
        for issue in report.get("blocking_issues") or []:
            if not isinstance(issue, dict):
                continue
            code = str(issue.get("code") or "").strip()
            if not code:
                continue
            failure_codes.append(
                {
                    "code": code,
                    "message": issue.get("message") or "",
                    "source": "workbook_evidence",
                    "issue": issue,
                }
            )
    return {"failure_codes": _dedupe_failure_code_dicts(failure_codes)}


def _repair_target_from_attempt(attempt: AttemptResult, public_feedback: dict[str, Any]) -> dict[str, Any]:
    failure_codes = [
        str(item.get("code") or "").strip()
        for item in public_feedback.get("failure_codes", [])
        if isinstance(item, dict) and str(item.get("code") or "").strip()
    ]
    reflection_plan = (attempt.reflection_report.get("bounded_repair_plan") or {})
    repair_scopes = [
        str(item).strip()
        for item in reflection_plan.get("repair_scopes", [])
        if str(item).strip()
    ]
    output_failure_codes = {
        "empty_solution_script",
        "missing_solution_script",
        "future_intent_solution_script",
        "missing_output_artifact",
    }
    if any(code in output_failure_codes for code in failure_codes):
        repair_scopes = _dedupe(
            [
                *repair_scopes,
                "code_writer_regenerate_script",
                "generated_code",
                "output_path",
                "final_output_write",
            ]
        )
        instruction = (
            "The previous attempt failed to produce a usable runtime artifact: the script was missing/empty "
            "or completed without writing the required output. If the script ran, first preserve its table "
            "logic and repair only the final output write/path; if the script was missing or blank, regenerate "
            "one complete runnable Python argparse script. Keep the same public task evidence and avoid "
            "unrelated table-semantics rewrites."
        )
        kind = "code_writer_output_failure"
    else:
        scope_by_failure_code = {
            # --- Pivot ---
            "multi_metric_groupby_pivot_drops_non_pivot_metrics": "pivot_block",
            "pivot_drops_named_aggregate_metrics": "pivot_block",
            "count_pivot_sparse_missing_values": "pivot_block",
            "count_pivot_blanket_zero_fill_after_left_merge": "pivot_block",
            "pivot_public_row_index_mismatch": "pivot_output_projection",
            "pivot_row_dimension_dropped_from_projection": "pivot_output_projection",
            "operation_plan_output_projection_violates_public_schema": "aggregate_pivot_output_projection",
            # --- Join ---
            "public_single_key_merge_uses_extra_keys": "join_key_binding",
            "public_single_key_merge_reintroduced_extra_key_filter": "join_key_binding",
            "inner_merge_loses_left_rows_under_left_retention_language": "join_cardinality",
            "payloadless_inner_merge_after_explicit_filter": "join_cardinality",
            "payloadless_left_merge_without_public_effect": "join_payload_usage",
            "key_only_payloadless_merge_without_public_effect": "join_payload_usage",
            "public_merge_input_not_loaded": "input_selection",
            "possible_join_explosion": "join_cardinality",
            "ambiguous_post_merge_payload_column": "merge_column_resolution",
            # --- Schema / Projection ---
            "final_projection_contains_split_source_check": "final_projection",
            "output_all_columns_missing_transformed_field": "final_projection",
            "named_aggregation_columns_interleaved": "final_projection",
            "aggregate_function_first_alias": "final_projection",
            "carried_field_before_intervening_merge_payload": "final_projection",
            "carried_field_mode_representative_without_public_evidence": "groupby_aggregation",
            # --- Conditional / Count ---
            "conditional_count_without_prefilter": "conditional_logic",
            "outlier_replacement_stat_includes_anomalies": "numeric_formula_block",
            "nonpositive_anomaly_mean_includes_anomalies": "numeric_formula_block",
            "unrequested_statistic_integer_narrowing": "numeric_dtype_preservation",
            # --- Sort ---
            "unrequested_stable_sort_kind": "sort_order",
            "unrequested_groupby_sort_false_for_public_pivot_summary": "sort_order",
            "prior_sort_preservation_uses_unstable_sort": "sort_lifecycle",
            "horizontal_concat_duplicate_column_lifecycle": "concat_column_lifecycle",
            "split_expand_width_not_guarded": "split_width_alignment",
            # --- Other semantic ---
            "model_declared_contract_ambiguity": "general_correctness",
            "groupby_grain_mismatch": "groupby_pivot_grain",
            "projected_merge_drops_later_fill_payload": "merge_column_resolution",
            "occurrence_pairing_merge_without_evidence": "join_key_binding",
            "semijoin_or_deduped_merge_without_evidence": "join_cardinality",
            "unreferenced_input_payload_leak": "final_projection",
            "identifier_sort_cast_to_numeric": "sort_order",
            "null_separator_concat": "null_handling",
            "source_column_retention": "schema_alignment",
            "split_delete_source_retained": "final_projection",
            "split_delete_semantic_aliases_retained": "final_projection",
            "large_external_mapping": "input_selection",
            "filtered_input_result_used": "input_selection",
            # Phase I: offline structure analysis scopes
            "offline_join_cardinality": "join_cardinality",
            "offline_sort_order": "sort_order",
            "offline_groupby_pivot_grain": "groupby_pivot_grain",
            "offline_conditional_logic": "conditional_logic",
            "offline_numeric_calculation": "numeric_calculation",
            "offline_merge_column_resolution": "merge_column_resolution",
            "offline_final_projection": "final_projection",
            "offline_output_production": "output_production",
            "offline_general_correctness": "general_correctness",
        }
        # Also extract repair_scope directly from hint dicts
        hint_scopes = [
            str(item.get("repair_scope") or "").strip()
            for item in public_feedback.get("failure_codes", [])
            if isinstance(item, dict) and str(item.get("repair_scope") or "").strip()
        ]
        repair_scopes = _dedupe(
            [
                *[
                    scope_by_failure_code[code]
                    for code in failure_codes
                    if code in scope_by_failure_code
                ],
                *hint_scopes,
                *repair_scopes,
            ]
        )
        instruction = (
            "Repair only within the listed public repair scopes. Preserve passing checks and do not use "
            "gold answers, evaluator diffs, expected values, task ids, or hidden fallback."
        )
        kind = "bounded_runtime_repair"
    return {
        "schema_version": "dataflow.sdk_runtime_repair_target.v1",
        "kind": kind,
        "failure_codes": _dedupe(failure_codes),
        "repair_allowed": bool(reflection_plan.get("repair_allowed")) or kind == "code_writer_output_failure",
        "repair_scopes": repair_scopes,
        "strategy": reflection_plan.get("strategy") or "inspect_more_or_stop",
        "instruction": instruction,
        "forbidden_runtime_inputs": [
            "gold answers",
            "expected values",
            "evaluator diffs",
            "oracle feedback",
            "task-id fallback",
        ],
    }


def _repair_context_from_attempt(
    attempt: AttemptResult,
    *,
    task_objective: str,
    workspace_manifest: list[dict[str, Any]],
    workbook_task_contract: dict[str, Any],
    data_profiling: dict[str, Any],
) -> dict[str, Any]:
    previous_code = _read_text_safely(attempt.script_path)
    stderr_text = str(attempt.execution_result.get("stderr") or "")
    # Phase A: block-level failure localization (LDB-style)
    failure_trace = locate_failure_block(previous_code, stderr_text)
    public_feedback = {
        "accepted_for_runtime": attempt.accepted_for_runtime,
        "hygiene_report": attempt.hygiene_report,
        "finalizer_reports": attempt.finalizer_reports,
        "semantic_risk_report": attempt.semantic_risk_report,
        "workbook_evidence_report": attempt.workbook_evidence_report,
        "reflection_report": attempt.reflection_report,
        "tabular_optimizer_plan_conformance": attempt.plan_conformance_report,
    }
    public_failure_feedback = _public_feedback_from_reports(
        hygiene_report=attempt.hygiene_report,
        finalizer_reports=attempt.finalizer_reports,
    )
    semantic_failure_feedback = _semantic_failure_feedback(attempt.semantic_risk_report)
    workbook_failure_feedback = _workbook_failure_feedback(attempt.workbook_evidence_report)
    public_failure_feedback["failure_codes"] = _dedupe_failure_code_dicts(
        [
            *(public_failure_feedback.get("failure_codes") or []),
            *(semantic_failure_feedback.get("failure_codes") or []),
            *(workbook_failure_feedback.get("failure_codes") or []),
        ]
    )
    public_feedback.update(public_failure_feedback)

    # Phase I: Offline output structure analysis (no gold data — uses task text + output schema)
    if not stderr_text.strip():
        # Script ran clean but offline eval failed — no structured error available.
        # Build repair hints from output structure vs task requirements.
        output_df = None
        processed_files = []
        execution = attempt.execution_result
        if isinstance(execution, dict):
            output_files = execution.get("output_files") or []
            processed_files = [str(f) for f in output_files if isinstance(f, (str, Path))]
        table_output_files = [
            pf
            for pf in processed_files
            if Path(pf).suffix.lower() in {".csv", ".tsv"}
        ]
        if table_output_files:
            try:
                import pandas as pd
                for pf in table_output_files:
                    pf_path = Path(pf)
                    if pf_path.suffix.lower() == '.csv' and pf_path.exists():
                        output_df = pd.read_csv(pf_path)
                        break
                    if pf_path.suffix.lower() == '.tsv' and pf_path.exists():
                        output_df = pd.read_csv(pf_path, sep="\t")
                        break
            except Exception:
                pass
        if table_output_files:
            offline_hints = build_offline_repair_hints(
                task_objective=task_objective,
                script_text=previous_code,
                output_df=output_df,
                data_profiling=data_profiling,
            )
            for hint in offline_hints:
                public_failure_feedback.setdefault("failure_codes", []).append({
                    "code": f"offline_{hint.get('scope', 'unknown')}",
                    "message": hint.get("hint", ""),
                    "source": "offline_structure_analysis",
                    "repair_scope": hint.get("scope", ""),
                })
            public_feedback.update(public_failure_feedback)
    repair_replay = build_experience_replay(
        task_objective=task_objective,
        workspace_manifest=workspace_manifest,
        workbook_task_contract=workbook_task_contract,
        data_profiling=data_profiling,
        runtime_phase="repair",
        generated_code=previous_code,
        execution_error=str(attempt.execution_result.get("stderr") or ""),
        public_report=json.dumps(
            {
                "semantic_risk_report": attempt.semantic_risk_report,
                "workbook_evidence_report": attempt.workbook_evidence_report,
                "hygiene_failures": public_failure_feedback.get("failure_codes", []),
                "tabular_optimizer_plan_conformance": attempt.plan_conformance_report,
            },
            ensure_ascii=False,
            default=str,
        ),
    )
    repair_replay_summary = summarize_experience_replay(repair_replay)
    repair_lesson_recall = repair_replay.get("lesson_recall_decision") if isinstance(repair_replay, dict) else {}
    repair_memory_preview = {
        "schema_version": "dataflow.sdk_repair_memory_preview.v1",
        "experience_replay_summary": repair_replay_summary,
        "lesson_recall_decision": repair_lesson_recall if isinstance(repair_lesson_recall, dict) else {},
        "selected_lesson_ids": list((repair_replay_summary.get("lesson_recall") or {}).get("minimal_applicable_lesson_ids") or []),
        "policy": [
            "repair memory preview is built from public task text, public inputs/profile, and external lessons only",
            "gold/evaluator/offline diff is not available to runtime repair",
            "repair may use only apply_now lessons that pass public evidence, deny-term, family, and scope gates",
        ],
    }
    # Phase J: Correctness refinement plan — new module, not a patch on repair loop.
    # Generated when script runs without error but output structure / semantic review
    # suggests the result is wrong. Uses only public info (task text + output structure).
    refinement_plan = None
    if not stderr_text.strip():
        output_df = None
        processed = []
        exec_result = attempt.execution_result
        if isinstance(exec_result, dict):
            processed = [str(f) for f in (exec_result.get("output_files") or []) if isinstance(f, (str, Path))]
        if processed:
            output_df = load_output_df(processed)
        refinement_plan = build_refinement_plan(
            task_objective=task_objective,
            script_text=previous_code,
            output_df=output_df,
            semantic_risk_report=attempt.semantic_risk_report,
        ).to_dict()

    return {
        "execution_error": attempt.execution_result.get("stderr", ""),
        "failure_trace": failure_trace,
        "repair_target": _repair_target_from_attempt(attempt, public_failure_feedback),
        "public_feedback": public_feedback,
        "refinement_plan": refinement_plan,
        "semantic_risk_review": {
            "semantic_risk_report": attempt.semantic_risk_report,
            "workbook_evidence_report": attempt.workbook_evidence_report,
            "reflection_router": attempt.reflection_report,
        },
        "tabular_optimizer_plan_conformance": attempt.plan_conformance_report,
        "reflection_review": attempt.reflection_report,
        "repair_memory_preview": repair_memory_preview,
        "previous_code_excerpt": previous_code[:12000],
        "previous_payload": {
            "script_path": attempt.script_path,
            "payload_summary": attempt.payload_summary,
            "repair_memory_preview": repair_memory_preview,
        },
    }


def _repair_context_public_preview(repair_context: dict[str, Any]) -> dict[str, Any]:
    reflection = repair_context.get("reflection_review") if isinstance(repair_context.get("reflection_review"), dict) else {}
    memory = repair_context.get("repair_memory_preview") if isinstance(repair_context.get("repair_memory_preview"), dict) else {}
    recall = memory.get("lesson_recall_decision") if isinstance(memory.get("lesson_recall_decision"), dict) else {}
    return {
        "schema_version": "dataflow.sdk_next_repair_context_preview.v1",
        "repair_target": repair_context.get("repair_target") if isinstance(repair_context.get("repair_target"), dict) else {},
        "repair_memory_preview": memory,
        "reflection_review": {
            "failure_families": list(reflection.get("failure_families") or []),
            "bounded_repair_plan": reflection.get("bounded_repair_plan") or {},
            "stop_reasons": list(reflection.get("stop_reasons") or []),
        },
        "lesson_recall": {
            "decision": recall.get("decision") or "",
            "runtime_phase": recall.get("runtime_phase") or "",
            "operation_families": list(recall.get("operation_families") or []),
            "apply_now_ids": list(recall.get("apply_now_ids") or []),
            "observe_only_ids": list(recall.get("observe_only_ids") or []),
            "blocked_ids": list(recall.get("blocked_ids") or []),
            "minimal_applicable_lesson_ids": list(recall.get("minimal_applicable_lesson_ids") or []),
        },
        "runtime_boundary": [
            "This preview is persisted for worker inspection and the next runtime repair prompt.",
            "It is built without gold answers, evaluator diffs, task-id fallback, or expected values.",
        ],
    }


async def _run_processing_orchestrator_with_task_timeout(**kwargs: Any) -> tuple[SDKProcessingPayload, SDKProcessingArtifacts]:
    timeout_sec = max(0.0, float(os.getenv("DF_PROCESSING_SDK_PROVIDER_TASK_TIMEOUT_SEC", "0") or 0))
    if timeout_sec <= 0:
        return await run_processing_orchestrator(**kwargs)
    try:
        return await asyncio.wait_for(run_processing_orchestrator(**kwargs), timeout=timeout_sec)
    except asyncio.TimeoutError as exc:
        raise RuntimeError(f"provider task timed out after {timeout_sec:g} seconds before final script") from exc


def _public_finalizer_mode(config: ProcessingClaudeSDKConfig) -> str:
    return normalize_public_finalizer_mode(getattr(config, "public_finalizer_mode", None))


def _semantic_public_finalizer_skip_report(config: ProcessingClaudeSDKConfig) -> dict[str, Any]:
    mode = _public_finalizer_mode(config)
    return {
        "schema_version": "dataflow.sdk_public_finalizer.v1",
        "status": "skipped",
        "mode": mode,
        "reason": "semantic_mutating_public_finalizers_disabled_for_general_capability",
        "claim_boundary": (
            "Production finalizer modes do not use deterministic CSV/workbook semantic repair or mutate outputs."
        ),
    }


def _build_public_finalizer_reports(
    *,
    config: ProcessingClaudeSDKConfig,
    output_artifact_contract_report: dict[str, Any],
    replay_kind: str,
) -> list[dict[str, Any]]:
    reports = [output_artifact_contract_report]
    if replay_kind == "artifact_copy_script":
        reports.append(
            {
                "schema_version": "dataflow.sdk_public_finalizer.v1",
                "status": "skipped",
                "reason": "artifact_copy_replay_preserves_frozen_checkpoint_artifact",
                "mode": _public_finalizer_mode(config),
            }
        )
        return reports
    reports.append(_semantic_public_finalizer_skip_report(config))
    return reports


def _incremental_latency_metrics(report: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(report, dict):
        return {
            "attempt_count": 0,
            "provider_ms": 0,
            "worker_and_validation_ms": 0,
        }
    attempt_count = 0
    provider_ms = 0
    attempt_ms = 0
    for step in report.get("steps") or []:
        if not isinstance(step, dict):
            continue
        for attempt in step.get("attempts") or []:
            if not isinstance(attempt, dict):
                continue
            attempt_count += 1
            attempt_ms += int(attempt.get("duration_ms") or 0)
            provider = attempt.get("provider") if isinstance(attempt.get("provider"), dict) else {}
            provider_ms += int(provider.get("duration_ms") or 0)
    return {
        "attempt_count": attempt_count,
        "provider_ms": provider_ms,
        "worker_and_validation_ms": max(0, attempt_ms - provider_ms),
        "physical_optimization": report.get("physical_optimization") or {},
    }


async def run_processing_task(*, task: Any, config: ProcessingClaudeSDKConfig) -> StandaloneRunResult:
    run_started = time.perf_counter()
    _public_finalizer_mode(config)
    preparation_started = time.perf_counter()
    run_dir = Path(task.output_dir).resolve()
    workspace_dir = run_dir / "workspace"
    attempts_dir = run_dir / "attempts"
    sheet_role_report_path = run_dir / "sheet_role_isolation_report.json"
    manifest = _copy_inputs(
        [Path(path) for path in task.input_paths],
        workspace_dir,
        task_objective=task.task_objective,
        isolation_report_path=sheet_role_report_path,
    )
    profile = _select_runtime_public_profile(
        manifest,
        task_objective=task.task_objective,
        provided_profile=task.data_profiling,
    )
    preparation_ms = int((time.perf_counter() - preparation_started) * 1000)
    planning_started = time.perf_counter()
    default_output_name = getattr(task, "default_output_name", "gt.csv") or "gt.csv"
    tabular_ir = build_tabular_ir(
        task_objective=task.task_objective,
        workspace_manifest=manifest,
        data_profiling=profile,
        workbook_task_contract=task.workbook_task_contract,
        default_output_name=default_output_name,
    )
    optimizer_plan = build_tabular_optimizer_plan(
        task_objective=task.task_objective,
        data_profiling=profile,
        tabular_ir=tabular_ir,
    )
    public_profile_path = run_dir / "public_profile.json"
    tabular_ir_path = run_dir / "tabular_ir.json"
    optimizer_plan_path = run_dir / "optimizer_plan.json"
    schema_plan_path = run_dir / "schema_plan.json"
    _write_json(public_profile_path, profile)
    _write_json(tabular_ir_path, tabular_ir)
    _write_json(optimizer_plan_path, optimizer_plan)
    _write_json(schema_plan_path, optimizer_plan.get("schema_plan") or {})
    planning_ms = int((time.perf_counter() - planning_started) * 1000)
    memory_started = time.perf_counter()
    memory_snapshot = build_memory_snapshot()
    experience_replay_summary = summarize_experience_replay(
        build_experience_replay(
            task_objective=task.task_objective,
            workspace_manifest=manifest,
            workbook_task_contract=task.workbook_task_contract,
            data_profiling=profile,
        )
    )
    memory_attribution = build_runtime_memory_attribution(
        memory_snapshot=memory_snapshot,
        experience_replay_summary=experience_replay_summary,
    )
    memory_ms = int((time.perf_counter() - memory_started) * 1000)
    sdk_cfg = _sdk_config(config)
    sdk_env = config.sdk_env()
    attempts: list[AttemptResult] = []
    combined_artifacts = SDKProcessingArtifacts()
    repair_context: dict[str, Any] | None = None
    replay_match = None
    if config.script_replay_enabled:
        replay_match = find_script_replay(
            library_path=config.script_replay_library,
            task_objective=task.task_objective,
            raw_paths=[item["workspace_path"] for item in manifest],
        )
    replay_consumed = False
    incremental_result = None
    incremental_consumed = False
    incremental_started = time.perf_counter()
    if not config.script_replay_enabled and not config.script_replay_only:
        incremental_result = await run_incremental_pipeline(
            run_dir=run_dir,
            task_objective=task.task_objective,
            workspace_manifest=manifest,
            data_profiling=profile,
            tabular_ir=tabular_ir,
            optimizer_plan=optimizer_plan,
            primary_model=config.model_name,
            fast_model=config.fast_model if config.node_model_routing else config.model_name,
            base_url=config.base_url,
            api_key=config.api_key,
            mode=config.incremental_execution,
            enable_fusion=config.incremental_fusion,
            max_fused_nodes=config.incremental_max_fused_nodes,
        )
    incremental_wall_ms = int((time.perf_counter() - incremental_started) * 1000)

    dual_task_evidence = _public_task_evidence(
        manifest=manifest,
        task_objective=task.task_objective,
        workbook_task_contract=task.workbook_task_contract,
        tabular_ir=tabular_ir,
        optimizer_plan=optimizer_plan,
    )
    dual_candidate_enabled = False
    dual_candidate_reasons: list[str] = []
    if incremental_result is not None and incremental_result.success:
        dual_candidate_enabled, dual_candidate_reasons = _dual_candidate_trigger(
            mode=sdk_cfg.dual_candidate_mode,
            tabular_ir=tabular_ir,
            optimizer_plan=optimizer_plan,
            incremental_report=incremental_result.report,
        )
    dual_candidate_attempts: dict[str, AttemptResult] = {}
    dual_candidate_selection: dict[str, Any] = {
        "enabled": dual_candidate_enabled,
        "trigger_reasons": list(dual_candidate_reasons),
    }
    dual_selected_attempt: int | None = None
    dual_abstain_repair_used = False
    dual_abstain_repair_in_flight = False

    max_attempts = config.repair_rounds + 1 + (1 if replay_match is not None else 0)
    if dual_candidate_enabled:
        max_attempts = max(max_attempts, 2)
    if config.script_replay_only:
        max_attempts = 1 if replay_match is not None else 1
    effective_max_attempts = max_attempts
    provider_runtime_error_extras_used = 0
    provider_runtime_error_extra_budget = _provider_runtime_error_extra_attempt_budget()
    # Phase 8: stop early after repeated provider timeouts. A timeout means the
    # model never produced a final script within the wall-clock budget; running
    # more repair rounds cannot fix an infrastructure timeout and only wastes
    # provider_task_timeout_sec per extra attempt. Two consecutive timeouts is
    # strong evidence the task is too heavy for the current budget.
    try:
        max_consecutive_timeouts = max(1, int(os.getenv("DF_PROCESSING_SDK_MAX_CONSECUTIVE_TIMEOUTS", "4")))
    except ValueError:
        max_consecutive_timeouts = 2
    consecutive_provider_timeouts = 0
    attempt_index = 0
    attempt_loop_started = time.perf_counter()
    while attempt_index < effective_max_attempts:
        dual_initial_origin = ""
        if dual_candidate_enabled and attempt_index == 0:
            dual_initial_origin = CandidateOrigin.INCREMENTAL.value
        elif dual_candidate_enabled and attempt_index == 1:
            dual_initial_origin = CandidateOrigin.MONOLITHIC.value
        use_replay = replay_match is not None and not replay_consumed
        replay_kind = ""
        if use_replay:
            replay_consumed = True
            replay_kind = str(replay_match.metadata.get("replay_kind") or "")
            payload = SDKProcessingPayload(
                summary="Replayed a prior successful script selected by public task/input fingerprint.",
                operation_plan=[
                    {
                        "node_id": node.get("node_id"),
                        "operation": node.get("primary_operation"),
                        "inputs": node.get("dependencies") or node.get("input_tables") or [],
                    }
                    for node in tabular_ir.get("nodes") or []
                    if isinstance(node, dict)
                ],
                final_script=Path(replay_match.script_path).read_text(encoding="utf-8", errors="ignore"),
                output_files=list(replay_match.output_files),
                assumptions=[
                    "script_replay_matched_exact_public_fingerprint",
                    f"script_sha256={replay_match.script_sha256}",
                ],
                self_checks=[
                    "replay matching used public task text and public input artifact hashes",
                    "no evaluator, gold, or task id was used for runtime matching",
                ],
            )
            sdk_artifacts = SDKProcessingArtifacts(
                transcript=[
                    {
                        "role": "runtime",
                        "text": "script replay matched public fingerprint; provider call skipped",
                        "script_replay": replay_match.to_runtime_dict(),
                    }
                ]
            )
        elif config.script_replay_only:
            payload = SDKProcessingPayload(
                summary="Script replay only mode: no public-fingerprint replay match; provider call skipped.",
                assumptions=[
                    "script_replay_only_no_match",
                    "no evaluator, gold, task id, or model call was used at runtime",
                ],
            )
            sdk_artifacts = SDKProcessingArtifacts(
                transcript=[
                    {
                        "role": "runtime",
                        "text": payload.summary,
                    }
                ]
            )
        elif incremental_result is not None and incremental_result.success and not incremental_consumed and not repair_context:
            incremental_consumed = True
            payload = incremental_result.payload or SDKProcessingPayload()
            sdk_artifacts = SDKProcessingArtifacts(
                transcript=list(incremental_result.transcript),
                usage=dict(incremental_result.usage),
                duration_ms=int(incremental_result.duration_ms),
                num_turns=sum(
                    len(step.get("attempts") or [])
                    for step in incremental_result.report.get("steps") or []
                    if isinstance(step, dict)
                ),
            )
        else:
            try:
                # Phase E: Best-of-N candidate generation (default N=1, off)
                bon = max(1, sdk_cfg.best_of_n)
                if bon > 1 and not repair_context and not dual_initial_origin:
                    # Only use Best-of-N for initial attempt, not repair
                    candidates_raw: list[tuple[SDKProcessingPayload, str, dict[str, Any]]] = []
                    for ci in range(bon):
                        div_params = candidate_diversity_params(ci, bon)
                        bon_payload, bon_artifacts = await _run_processing_orchestrator_with_task_timeout(
                            workspace_root=workspace_dir,
                            cfg=sdk_cfg,
                            env=sdk_env,
                            settings=None,
                            setting_sources=None,
                            task_objective=task.task_objective,
                            score_rule=task.score_rule,
                            workspace_manifest=manifest,
                            workbook_task_contract=task.workbook_task_contract,
                            data_profiling=profile,
                            tabular_ir=tabular_ir,
                            optimizer_plan=optimizer_plan,
                            repair_context=None,
                            **({k: v for k, v in div_params.items() if k in ("effort",)}),
                        )
                        script_text = bon_payload.final_script or ""
                        candidates_raw.append((bon_payload, script_text, {"effort": div_params.get("effort", "medium")}))
                        if ci == 0:
                            sdk_artifacts = bon_artifacts  # Keep first artifacts as primary
                        else:
                            sdk_artifacts.merge(bon_artifacts)
                    # Select best candidate
                    features = detect_task_features(task.task_objective, task.input_paths)
                    best_idx, payload, _ = select_best_candidate(candidates_raw, features)
                    logger.info("best_of_%d selected candidate %d (of %d)", bon, best_idx + 1, bon)
                else:
                    payload, sdk_artifacts = await _run_processing_orchestrator_with_task_timeout(
                        workspace_root=workspace_dir,
                        cfg=sdk_cfg,
                        env=sdk_env,
                        settings=None,
                        setting_sources=None,
                        task_objective=task.task_objective,
                        score_rule=task.score_rule,
                        workspace_manifest=manifest,
                        workbook_task_contract=task.workbook_task_contract,
                        data_profiling=profile,
                        tabular_ir=tabular_ir,
                        optimizer_plan=optimizer_plan,
                        repair_context=None if dual_initial_origin == CandidateOrigin.MONOLITHIC.value else repair_context,
                    )
            except Exception as exc:
                prompt_budget_seed = json.dumps(
                    {
                        "task_objective": task.task_objective,
                        "workspace_manifest": manifest,
                        "workbook_task_contract": task.workbook_task_contract,
                        "data_profiling": profile,
                        "experience_replay_summary": experience_replay_summary,
                        "repair_context_present": repair_context is not None,
                    },
                    ensure_ascii=False,
                    default=str,
                )
                payload = SDKProcessingPayload(
                    summary=f"Provider/runtime error before final script: {type(exc).__name__}: {exc}",
                    assumptions=["provider_or_sdk_runtime_error_captured_as_attempt"],
                )
                sdk_artifacts = SDKProcessingArtifacts(
                    transcript=[
                        {
                            "role": "runtime",
                            "text": payload.summary,
                            "runtime_budget": _provider_runtime_budget_snapshot(
                                prompt=prompt_budget_seed,
                                timeout_sec=float(os.getenv("DF_PROCESSING_SDK_PROVIDER_TIMEOUT_SEC") or 0),
                                retries=int(os.getenv("DF_PROCESSING_SDK_PROVIDER_RETRIES") or 0),
                                retry_delay_sec=float(os.getenv("DF_PROCESSING_SDK_PROVIDER_RETRY_DELAY_SEC") or 0),
                            ),
                            "runtime_budget_source": "standalone_runner_provider_exception",
                        }
                    ],
                    parse_error=repr(exc),
                )
        combined_artifacts.merge(sdk_artifacts)
        if dual_initial_origin:
            attempt_dir = run_dir / "candidates" / dual_initial_origin
        else:
            attempt_dir = attempts_dir / f"attempt_{attempt_index + 1}"
        output_dir = attempt_dir / "output"
        script_path = attempt_dir / "solution.py"
        attempt_dir.mkdir(parents=True, exist_ok=True)
        if output_dir.exists():
            resolved_output = output_dir.resolve()
            resolved_attempt = attempt_dir.resolve()
            if resolved_attempt not in resolved_output.parents:
                raise RuntimeError(f"Refusing to clear output outside attempt dir: {resolved_output}")
            shutil.rmtree(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        script_path.write_text(payload.final_script or "", encoding="utf-8")
        hygiene_path = attempt_dir / "solution.hygiene.py"
        raw_pre_final_lesson_guard = review_pre_final_lesson_guard(
            script_path=script_path,
            task_objective=task.task_objective,
            raw_paths=[item["workspace_path"] for item in manifest],
            experience_replay_summary=experience_replay_summary,
        )
        hygiene_report = review_generated_script(
            script_path,
            raw_paths=[item["workspace_path"] for item in manifest],
            task_objective=task.task_objective,
            patched_script_path=hygiene_path,
        )
        if raw_pre_final_lesson_guard.get("valid") is not True:
            execution_script = script_path
        else:
            execution_script = hygiene_path if hygiene_path.exists() else script_path
        plan_conformance_report = review_plan_conformance(
            script_path=execution_script,
            operation_plan=payload.operation_plan,
            tabular_ir=tabular_ir,
            optimizer_plan=optimizer_plan,
        )
        pre_execution_guard = _merge_pre_execution_guards(
            script_structure_guard=_pre_execution_script_guard(
                execution_script,
                task_objective=task.task_objective,
                tabular_ir=tabular_ir,
                workbook_task_contract=task.workbook_task_contract,
            ),
            pre_final_lesson_guard=raw_pre_final_lesson_guard,
            plan_conformance_guard=plan_conformance_report,
        )
        if pre_execution_guard["valid"]:
            execution = run_solution_script(
                script_path=execution_script,
                input_dir=workspace_dir,
                output_dir=output_dir,
                timeout_sec=config.execution_timeout_sec,
            )
        else:
            execution = _blocked_execution_result(
                script_path=execution_script,
                input_dir=workspace_dir,
                output_dir=output_dir,
                guard_report=pre_execution_guard,
            )
        processed_files = execution.output_files
        run_modality = _infer_run_modality(manifest, task.task_objective)
        output_artifact_contract_report = _output_artifact_contract_report(
            execution=execution,
            output_dir=output_dir,
            modality=run_modality,
            expected_csv_name=default_output_name,
        )
        finalizer_reports = _build_public_finalizer_reports(
            config=config,
            output_artifact_contract_report=output_artifact_contract_report,
            replay_kind=replay_kind,
        )
        try:
            generated_code = execution_script.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            generated_code = payload.final_script or ""
        hygiene_report_dict = hygiene_report.to_dict()
        hygiene_report_dict["pre_execution_script_guard"] = pre_execution_guard
        hygiene_report_dict["pre_final_lesson_guard"] = raw_pre_final_lesson_guard
        hygiene_report_dict["tabular_optimizer_plan_conformance"] = plan_conformance_report
        post_finalizer_files = [str(path) for path in _find_artifacts(output_dir)]
        workbook_evidence_report = review_workbook_output_evidence(
            task_objective=task.task_objective,
            raw_paths=[Path(item["workspace_path"]) for item in manifest],
            processed_files=post_finalizer_files,
            workbook_task_contract=task.workbook_task_contract,
            tabular_ir=tabular_ir,
        )
        semantic_risk_report = review_semantic_risk(
            task_objective=task.task_objective,
            payload=payload,
            executable_script_path=execution_script,
            processed_files=post_finalizer_files,
            public_feedback=_public_feedback_from_reports(
                hygiene_report=hygiene_report_dict,
                finalizer_reports=finalizer_reports,
            ),
            data_profiling=profile,
        ).to_dict()
        basic_accepted = _runtime_accepts(execution, output_dir, expected_csv_name=default_output_name)
        semantic_gate_valid = bool(semantic_risk_report.get("valid", True))
        workbook_evidence_valid = _workbook_evidence_valid(workbook_evidence_report)
        accepted_before_reflection_guard = bool(
            basic_accepted
            and (semantic_gate_valid or not config.semantic_acceptance_gate)
            and workbook_evidence_valid
        )
        reflection_report = build_reflection_context(
            task_objective=task.task_objective,
            modality=run_modality,
            generated_code=generated_code,
            execution_result=execution.to_dict(),
            hygiene_report=hygiene_report_dict,
            finalizer_reports=finalizer_reports,
            public_validation_report={
                "payload_summary": payload.summary,
                "provider_or_runtime_error": "Provider/runtime error" in (payload.summary or ""),
                "basic_runtime_accepted": basic_accepted,
                "runtime_accepted": accepted_before_reflection_guard,
                "semantic_gate_enabled": config.semantic_acceptance_gate,
                "semantic_gate_valid": semantic_gate_valid,
                "semantic_risk_report": semantic_risk_report,
                "workbook_evidence_report": workbook_evidence_report,
                "workbook_evidence_valid": workbook_evidence_valid,
                "public_semantic_checks_valid": workbook_evidence_valid,
            },
            public_evidence=_public_evidence_for_run(manifest, task.task_objective, task.workbook_task_contract, profile),
        )
        reflection_broadness_report = _reflection_broadness_report(reflection_report)
        reflection_report["reflection_broadness_report"] = reflection_broadness_report
        if not reflection_broadness_report["valid"]:
            stop_reasons = list(reflection_report.get("stop_reasons") or [])
            stop_reasons.append("reflection_replay_too_broad_for_runtime_acceptance")
            reflection_report["stop_reasons"] = sorted(set(str(item) for item in stop_reasons if str(item).strip()))
        reflection_acceptance = _reflection_acceptance_guard(
            accepted_before_reflection_guard=accepted_before_reflection_guard,
            reflection_report=reflection_report,
            reflection_broadness_report=reflection_broadness_report,
        )
        accepted = bool(reflection_acceptance["accepted_after_reflection_guard"])
        reflection_report["runtime_acceptance_after_reflection_guard"] = reflection_acceptance
        # Phase A: static script structure analysis
        script_structure = analyze_script_structure(generated_code)
        attempt = AttemptResult(
            attempt_index=attempt_index + 1,
            payload_summary=payload.summary,
            script_path=str(execution_script),
            hygiene_report=hygiene_report_dict,
            execution_result=execution.to_dict(),
            finalizer_reports=finalizer_reports,
            semantic_risk_report=semantic_risk_report,
            workbook_evidence_report=workbook_evidence_report,
            reflection_report=reflection_report,
            payload_parse_reports=list(sdk_artifacts.payload_parse_reports or []),
            plan_conformance_report=plan_conformance_report,
            artifact_hashes=_artifact_hashes(output_dir),
            accepted_for_runtime=accepted,
            candidate_origin=dual_initial_origin,
            candidate_output_dir=str(output_dir),
        )
        # Semantic quality: independent from runtime acceptance.
        # Even when gate is off and script ran, unresolved issues signal refinement needed.
        semantic_issue_count = (
            len(semantic_risk_report.get("blocking_issues") or [])
            + len(semantic_risk_report.get("advisory_public_failures") or [])
        )
        semantic_ok = semantic_issue_count == 0
        # Generate repair context for two cases:
        #   1. not accepted (standard: runtime or semantic gate rejection)
        #   2. accepted but semantic issues remain (gate-off refinement)
        should_repair = (not dual_initial_origin and not dual_abstain_repair_in_flight) and (
            not accepted or (accepted and not semantic_ok)
        )
        if should_repair:
            repair_context = _repair_context_from_attempt(
                attempt,
                task_objective=task.task_objective,
                workspace_manifest=manifest,
                workbook_task_contract=task.workbook_task_contract,
                data_profiling=profile,
            )
            attempt.next_repair_context_preview = _repair_context_public_preview(repair_context)
        attempts.append(attempt)
        if dual_initial_origin:
            dual_candidate_attempts[dual_initial_origin] = attempt
        _write_json(attempt_dir / "attempt.json", asdict(attempt))
        _write_json(attempt_dir / "model_operation_plan.json", payload.operation_plan)
        _write_json(
            attempt_dir / "operation_plan_metadata.json",
            {
                "schema_version": "dataflow.sdk_operation_plan_metadata.v1",
                "source": payload.operation_plan_source,
                "node_count": len(payload.operation_plan or []),
                "public_ir_recovery": payload.operation_plan_source == "deterministic_public_ir_recovery",
            },
        )
        _write_json(attempt_dir / "plan_conformance.json", plan_conformance_report)
        # Phase A: persist script structure analysis alongside attempt
        if script_structure:
            _write_json(attempt_dir / "script_structure.json", script_structure)
        if dual_candidate_enabled and dual_initial_origin == CandidateOrigin.INCREMENTAL.value:
            attempt_index += 1
            continue
        if dual_candidate_enabled and dual_initial_origin == CandidateOrigin.MONOLITHIC.value:
            incremental_attempt = dual_candidate_attempts[CandidateOrigin.INCREMENTAL.value]
            monolithic_attempt = dual_candidate_attempts[CandidateOrigin.MONOLITHIC.value]
            decision = select_public_candidate(
                (
                    _attempt_public_candidate(
                        candidate_id=CandidateOrigin.INCREMENTAL.value,
                        origin=CandidateOrigin.INCREMENTAL,
                        attempt=incremental_attempt,
                        task_evidence=dual_task_evidence,
                        incremental_report=incremental_result.report if incremental_result is not None else None,
                    ),
                    _attempt_public_candidate(
                        candidate_id=CandidateOrigin.MONOLITHIC.value,
                        origin=CandidateOrigin.MONOLITHIC,
                        attempt=monolithic_attempt,
                        task_evidence=dual_task_evidence,
                    ),
                ),
                dual_task_evidence,
            )
            dual_candidate_selection = _public_selection_dict(decision, reasons=dual_candidate_reasons)
            _write_json(run_dir / "dual_candidate_selection.json", dual_candidate_selection)
            if decision.status is SelectionStatus.SELECTED:
                selected_attempt = dual_candidate_attempts[decision.selected_candidate_id]
                dual_selected_attempt = selected_attempt.attempt_index
                break
            if sdk_cfg.dual_candidate_abstain_repair_seed and not dual_abstain_repair_used:
                eligible = [item for item in decision.evaluations if item.eligible]
                if eligible:
                    seed = max(eligible, key=lambda item: (item.coverage, item.support_score, item.candidate_id))
                    seed_attempt = dual_candidate_attempts[seed.candidate_id]
                    repair_context = _repair_context_from_attempt(
                        seed_attempt,
                        task_objective=task.task_objective,
                        workspace_manifest=manifest,
                        workbook_task_contract=task.workbook_task_contract,
                        data_profiling=profile,
                    )
                    dual_abstain_repair_used = True
                    dual_abstain_repair_in_flight = True
                    effective_max_attempts = max(effective_max_attempts, attempt_index + 2)
                    attempt_index += 1
                    continue
            break
        if dual_abstain_repair_in_flight:
            if accepted and semantic_ok:
                dual_selected_attempt = attempt.attempt_index
                dual_candidate_selection["repair_seed_result"] = "accepted"
            else:
                dual_candidate_selection["repair_seed_result"] = "not_accepted"
            _write_json(run_dir / "dual_candidate_selection.json", dual_candidate_selection)
            break
        # Phase 8: track consecutive provider timeouts and stop early. Repair
        # cannot fix an infrastructure timeout, and each extra attempt burns a
        # full task-timeout window. Only count true provider/runtime timeouts.
        if not accepted and _provider_runtime_error_attempt(attempt):
            consecutive_provider_timeouts += 1
        else:
            consecutive_provider_timeouts = 0
        if (
            not accepted
            and _provider_runtime_error_attempt(attempt)
            and consecutive_provider_timeouts < max_consecutive_timeouts
            and provider_runtime_error_extras_used < provider_runtime_error_extra_budget
            and not config.script_replay_only
        ):
            provider_runtime_error_extras_used += 1
            effective_max_attempts += 1
        if (
            not accepted
            and consecutive_provider_timeouts >= max_consecutive_timeouts
        ):
            # Give up on this task: repeated provider timeouts are an
            # infrastructure limit, not a repairable table-semantics failure.
            break
        # Exit condition: two orthogonal signals — runtime acceptance AND semantic quality.
        # When gate is ON:  semantic_ok = no blocking issues (standard behavior)
        # When gate is OFF: semantic_ok = no blocking AND no advisory issues
        # If runtime_ok but !semantic_ok → continue loop (refinement, not rejection)
        if accepted and semantic_ok:
            break
        attempt_index += 1

    attempt_loop_ms = int((time.perf_counter() - attempt_loop_started) * 1000)

    transcript_path = run_dir / "transcript.json"
    _write_json(
        transcript_path,
        {
            "transcript": combined_artifacts.transcript,
            "tool_calls": combined_artifacts.tool_calls,
            "usage": combined_artifacts.usage,
            "cost": combined_artifacts.total_cost_usd,
            "duration_ms": combined_artifacts.duration_ms,
            "num_turns": combined_artifacts.num_turns,
        },
    )
    selected = (
        dual_selected_attempt
        if dual_candidate_enabled
        else next((attempt.attempt_index for attempt in attempts if attempt.accepted_for_runtime), None)
    )
    # LATENCY OPTIMIZATION: keep provider, worker/validation, and wall-clock
    # timing separate so routing changes can be evaluated despite API jitter.
    incremental_latency = _incremental_latency_metrics(
        incremental_result.report if incremental_result is not None else None
    )
    fallback_provider_ms = (
        int(combined_artifacts.duration_ms)
        if incremental_result is None or not incremental_result.success
        else 0
    )
    latency_breakdown = {
        "schema_version": "dataflow.sdk_latency_breakdown.v1",
        "preparation_ms": preparation_ms,
        "planning_ms": planning_ms,
        "memory_context_ms": memory_ms,
        "incremental_wall_ms": incremental_wall_ms,
        "incremental": incremental_latency,
        "attempt_loop_ms": attempt_loop_ms,
        "artifact_reported_ms": int(combined_artifacts.duration_ms),
        "provider_reported_ms": int(incremental_latency["provider_ms"])
        + fallback_provider_ms,
        "total_wall_ms": int((time.perf_counter() - run_started) * 1000),
    }
    result = StandaloneRunResult(
        task_id=task.task_id,
        run_dir=str(run_dir),
        attempts=attempts,
        success=selected is not None,
        selected_attempt=selected,
        sdk_usage=combined_artifacts.usage,
        transcript_path=str(transcript_path),
        memory_snapshot=memory_snapshot,
        experience_replay_summary=experience_replay_summary,
        memory_attribution=memory_attribution,
        tabular_ir_path=str(tabular_ir_path),
        optimizer_plan_path=str(optimizer_plan_path),
        schema_plan_path=str(schema_plan_path),
        public_profile_path=str(public_profile_path),
        sheet_role_report_path=str(sheet_role_report_path),
        node_model_manifest=sdk_cfg.node_model_manifest(),
        incremental_execution_path=str(run_dir / "incremental_execution" / "report.json"),
        incremental_execution_used=bool(incremental_result is not None and incremental_result.success),
        dual_candidate_selection=dual_candidate_selection,
        latency_breakdown=latency_breakdown,
    )
    _write_json(run_dir / "run_summary.json", result.to_dict())
    return result
