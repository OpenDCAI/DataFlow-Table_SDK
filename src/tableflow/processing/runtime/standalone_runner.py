from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import sys
import time
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from functools import lru_cache
from typing import Any

import pandas as pd
from openpyxl import load_workbook
from .ooxml_preflight import validate_workbook_package

from ..config import ProcessingClaudeSDKConfig, normalize_public_finalizer_mode
from ..sandbox.python_runner import PythonExecutionResult, run_solution_script
from ..hygiene import review_generated_script
from .config import SDKProcessingConfig
from .candidate_selector import select_best_candidate, candidate_diversity_params
from .candidate_ledger import select_candidate_ledger
from .evidence_policy import EvidenceSource as AuthoritySource
from .evidence_repair import build_evidence_repair_context, build_evidence_repair_preview
from .execution_events import dispatch_execution_event, normalize_execution_event, make_execution_event
from .formula_semantics import (
    FormulaBindingGraph,
    FormulaValidationReport,
    WorkbookFormulaGraph,
    build_formula_binding_graph,
    build_workbook_formula_graph,
    validate_formula_bindings,
)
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
from .models import SDKCompletionAction, SDKProcessingPayload
from .incremental_execution import run_incremental_pipeline
from ..prompts.system_prompts import detect_task_features
from .memory_attribution import build_runtime_memory_attribution
from .memory_snapshot import build_memory_snapshot
from ..agents.orchestrator import (
    ProcessingRuntimePause,
    SDKProcessingArtifacts,
    _candidate_probe_root,
    _is_transient_provider_exception,
    run_processing_orchestrator,
)
from .candidate_probe import CandidateProbeSession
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
from .workbook_artifact_diff import (
    WorkbookArtifactDiffReport,
    review_workbook_artifact_diff,
)
from .workbook_local_repair import run_bounded_local_repair
from .workbook_evidence_store import WorkbookEvidenceStore
from .workbook_semantic_compiler import (
    WorkbookSemanticContract,
    compile_workbook_semantics,
    reconcile_workbook_operation_intent,
    workbook_semantic_engine_enabled,
)
from .workbook_transaction import validate_workbook_transaction
from .workbook_sheet_roles import compact_sheet_role_report, isolate_workbook_sheet_values
from .ooxml_preflight import stage_public_input


logger = logging.getLogger(__name__)


def _is_linklike(path: Path) -> bool:
    """Check the user-visible path before resolving it.

    ``Path.resolve()`` follows a link, so checking ``is_symlink`` only after
    resolving loses the very signal the publication boundary is meant to
    enforce.  ``is_junction`` is available on newer Windows Python builds;
    keep the fallback for the supported older runtimes.
    """

    if path.is_symlink():
        return True
    checker = getattr(path, "is_junction", None)
    return bool(checker()) if callable(checker) else False


# Physical names inside a run are deliberately short. Service and benchmark
# callers often already have a deep, descriptive run root; repeating semantic
# names below that root can turn a completed paid generation into a Windows
# MAX_PATH failure. The semantic meaning remains in run_manifest.json and the
# typed result records.
_PRIVATE_WORKSPACE_DIR = "w"
_PRIVATE_ATTEMPTS_DIR = "a"
_PRIVATE_CANDIDATES_DIR = "c"
_PRIVATE_ATTEMPT_OUTPUT_DIR = "o"
_PRIVATE_SCRIPT_NAME = "s.py"
_PRIVATE_HYGIENE_SCRIPT_NAME = "h.py"
_PRIVATE_INCREMENTAL_DIR = "i"
_PRIVATE_INCREMENTAL_REPORT_NAME = "r.json"
_WINDOWS_DIRECTORY_PATH_LIMIT = 247
_WINDOWS_FILE_PATH_LIMIT = 259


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
    workbook_semantic_transaction_report: dict[str, Any] = field(default_factory=dict)
    workbook_artifact_diff_report: dict[str, Any] = field(default_factory=dict)
    formula_validation_report: dict[str, Any] = field(default_factory=dict)
    reflection_report: dict[str, Any] = field(default_factory=dict)
    payload_parse_reports: list[dict[str, Any]] = field(default_factory=list)
    candidate_probe_validation: dict[str, Any] = field(default_factory=dict)
    candidate_probe_report: dict[str, Any] = field(default_factory=dict)
    plan_conformance_report: dict[str, Any] = field(default_factory=dict)
    operation_graph_validation: dict[str, Any] = field(default_factory=dict)
    artifact_hashes: dict[str, str] = field(default_factory=dict)
    next_repair_context_preview: dict[str, Any] = field(default_factory=dict)
    completion_origin: str = ""
    runtime_safety_accepted: bool = False
    model_confirmed_submission: bool = False
    accepted_for_runtime: bool = False
    candidate_origin: str = ""
    candidate_output_dir: str = ""
    input_unchanged: bool = True
    completion_action: dict[str, Any] = field(default_factory=dict)
    candidate_publication: dict[str, Any] = field(default_factory=dict)


@dataclass
class StandaloneRunResult:
    task_id: str
    run_dir: str
    attempts: list[AttemptResult]
    success: bool
    selected_attempt: int | None
    sdk_usage: dict[str, Any]
    transcript_path: str
    selected_output_dir: str = ""
    selected_artifacts: list[str] = field(default_factory=list)
    artifact_recovery: dict[str, Any] = field(default_factory=dict)
    memory_snapshot: dict[str, Any] = field(default_factory=dict)
    experience_replay_summary: dict[str, Any] = field(default_factory=dict)
    memory_attribution: dict[str, Any] = field(default_factory=dict)
    tabular_ir_path: str = ""
    optimizer_plan_path: str = ""
    schema_plan_path: str = ""
    public_profile_path: str = ""
    workbook_semantic_contract_path: str = ""
    input_formula_graph_path: str = ""
    sheet_role_report_path: str = ""
    node_model_manifest: dict[str, Any] = field(default_factory=dict)
    incremental_execution_path: str = ""
    incremental_execution_used: bool = False
    dual_candidate_selection: dict[str, Any] = field(default_factory=dict)
    candidate_ledger: dict[str, Any] = field(default_factory=dict)
    latency_breakdown: dict[str, Any] = field(default_factory=dict)
    termination_report: dict[str, Any] = field(default_factory=dict)
    request_events: list[dict[str, Any]] = field(default_factory=list)
    task_outcome: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "run_dir": self.run_dir,
            "attempts": [asdict(attempt) for attempt in self.attempts],
            "success": self.success,
            "selected_attempt": self.selected_attempt,
            "selected_output_dir": self.selected_output_dir,
            "selected_artifacts": list(self.selected_artifacts),
            "artifact_recovery": dict(self.artifact_recovery),
            "sdk_usage": self.sdk_usage,
            "transcript_path": self.transcript_path,
            "memory_snapshot": self.memory_snapshot,
            "experience_replay_summary": self.experience_replay_summary,
            "memory_attribution": self.memory_attribution,
            "tabular_ir_path": self.tabular_ir_path,
            "optimizer_plan_path": self.optimizer_plan_path,
            "schema_plan_path": self.schema_plan_path,
            "public_profile_path": self.public_profile_path,
            "workbook_semantic_contract_path": self.workbook_semantic_contract_path,
            "input_formula_graph_path": self.input_formula_graph_path,
            "sheet_role_report_path": self.sheet_role_report_path,
            "node_model_manifest": self.node_model_manifest,
            "incremental_execution_path": self.incremental_execution_path,
            "incremental_execution_used": self.incremental_execution_used,
            "dual_candidate_selection": self.dual_candidate_selection,
            "candidate_ledger": self.candidate_ledger,
            "latency_breakdown": self.latency_breakdown,
            "termination_report": self.termination_report,
            "request_events": list(self.request_events),
            "task_outcome": dict(self.task_outcome),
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


def _private_layout_manifest() -> dict[str, Any]:
    return {
        "schema_version": "dataflow.processing.private_layout.v1",
        "workspace_dir": _PRIVATE_WORKSPACE_DIR,
        "attempts_dir": _PRIVATE_ATTEMPTS_DIR,
        "candidates_dir": _PRIVATE_CANDIDATES_DIR,
        "attempt_output_dir": _PRIVATE_ATTEMPT_OUTPUT_DIR,
        "solution_script": _PRIVATE_SCRIPT_NAME,
        "hygiene_script": _PRIVATE_HYGIENE_SCRIPT_NAME,
        "incremental_report": (
            f"{_PRIVATE_INCREMENTAL_DIR}/{_PRIVATE_INCREMENTAL_REPORT_NAME}"
        ),
        "reason": "bounded_private_paths_with_semantics_in_manifests",
    }


def _assert_private_run_path_budget(
    run_dir: Path,
    *,
    output_names: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Fail before provider work when the private run cannot fit on Windows."""

    root = run_dir.resolve()
    if os.name != "nt":
        return {
            "schema_version": "dataflow.processing.path_budget.v1",
            "status": "not_applicable",
            "platform": os.name,
        }

    attempt_root = root / _PRIVATE_ATTEMPTS_DIR / "999"
    candidate_root = root / _PRIVATE_CANDIDATES_DIR / "m"
    probe_root = root / ".p" / "12345678" / "p1"
    directory_candidates = (
        root,
        root / _PRIVATE_WORKSPACE_DIR,
        attempt_root,
        attempt_root / _PRIVATE_ATTEMPT_OUTPUT_DIR,
        attempt_root / ".t",
        candidate_root / _PRIVATE_ATTEMPT_OUTPUT_DIR,
        candidate_root / ".t",
        probe_root / _PRIVATE_ATTEMPT_OUTPUT_DIR,
        probe_root / ".t",
    )
    file_candidates = [
        root / "workbook_semantic_contract.json",
        root / "sheet_role_isolation_report.json",
        attempt_root / "workbook_semantic_transaction.json",
        attempt_root / "operation_plan_metadata.json",
        attempt_root / _PRIVATE_SCRIPT_NAME,
        root / _PRIVATE_INCREMENTAL_DIR / _PRIVATE_INCREMENTAL_REPORT_NAME,
        probe_root / "c.py",
    ]
    for name in output_names:
        safe_name = Path(str(name)).name
        if safe_name:
            file_candidates.append(
                attempt_root / _PRIVATE_ATTEMPT_OUTPUT_DIR / safe_name
            )

    longest_directory = max(directory_candidates, key=lambda path: len(str(path)))
    longest_file = max(file_candidates, key=lambda path: len(str(path)))
    directory_length = len(str(longest_directory))
    file_length = len(str(longest_file))
    violations: list[str] = []
    if directory_length > _WINDOWS_DIRECTORY_PATH_LIMIT:
        violations.append(
            f"directory={directory_length}>{_WINDOWS_DIRECTORY_PATH_LIMIT}:"
            f"{longest_directory}"
        )
    if file_length > _WINDOWS_FILE_PATH_LIMIT:
        violations.append(
            f"file={file_length}>{_WINDOWS_FILE_PATH_LIMIT}:{longest_file}"
        )
    if violations:
        raise RuntimeError(
            "processing_private_run_path_budget_exceeded_before_provider; "
            "use a shorter task.output_dir; "
            + "; ".join(violations)
        )
    return {
        "schema_version": "dataflow.processing.path_budget.v1",
        "status": "passed",
        "platform": os.name,
        "directory_limit": _WINDOWS_DIRECTORY_PATH_LIMIT,
        "file_limit": _WINDOWS_FILE_PATH_LIMIT,
        "longest_directory_length": directory_length,
        "longest_file_length": file_length,
    }


def _copy_inputs(
    input_paths: list[Path],
    workspace_dir: Path,
    *,
    task_objective: str = "",
    isolation_report_path: Path | None = None,
    isolate_sheet_roles: bool = False,
    copy_limit_mb: int = 25,
) -> list[dict[str, Any]]:
    sources = [Path(source).resolve() for source in input_paths]
    for source in sources:
        if not source.is_file():
            raise FileNotFoundError(f"Processing input not found: {source}")
    max_bytes = max(0, int(copy_limit_mb)) * 1024 * 1024
    total_bytes = sum(source.stat().st_size for source in sources)
    if max_bytes and total_bytes > max_bytes:
        raise RuntimeError(
            "processing_workspace_copy_limit_exceeded:"
            f"{total_bytes}>{max_bytes}"
        )

    # This is a private staging area, never a user output directory.
    # Recreate it for each invocation so a resumed task cannot expose stale
    # input copies to the model. Validate the narrow target before deletion.
    if workspace_dir.name != _PRIVATE_WORKSPACE_DIR:
        raise ValueError(f"Refusing to reset non-workspace staging path: {workspace_dir}")
    if workspace_dir.exists():
        if workspace_dir.is_symlink():
            raise RuntimeError(f"Refusing to reset symlinked workspace: {workspace_dir}")
        shutil.rmtree(workspace_dir)
    workspace_dir.mkdir(parents=True, exist_ok=False)
    manifest: list[dict[str, Any]] = []
    reports: list[dict[str, Any]] = []
    multiple_inputs = len(sources) > 1
    for index, source_path in enumerate(sources, start=1):
        suffix = source_path.suffix.lower()
        local_name = f"input{index if multiple_inputs else ''}{suffix}"
        target = workspace_dir / local_name
        workbook_runtime_v2 = _workbook_runtime_v2_enabled()
        preflight_report: dict[str, object] | None = None
        if workbook_runtime_v2:
            preflight_report = stage_public_input(source_path, target)
        else:
            shutil.copy2(source_path, target)
        if isolate_sheet_roles:
            try:
                role_report = isolate_workbook_sheet_values(target, task_objective=task_objective)
            except Exception:
                target.unlink(missing_ok=True)
                raise
        else:
            role_report = {
                "schema_version": "dataflow.runtime_sheet_role_policy.v1",
                "applied": False,
                "policy": "disabled_by_default_product_policy",
                "classification_inputs": [],
                "evaluation_artifacts_used": False,
                "isolated_sheet_count": 0,
                "sheets": [],
            }
        compact_role_report = compact_sheet_role_report(role_report)
        report_item = {
            "input_index": index,
            "local_name": local_name,
            "source_name": source_path.name,
            **role_report,
        }
        if preflight_report is not None:
            report_item["workbook_preflight"] = preflight_report
        reports.append(report_item)
        source_sha256 = _sha256_file(source_path)
        staged_sha256 = _sha256_file(target)
        manifest_item = {
            "input_index": index,
            "source_path": str(source_path),
            "workspace_path": str(target),
            "local_name": local_name,
            "source_name": source_path.name,
            "suffix": suffix,
            "source_sha256": source_sha256,
            "source_size_bytes": source_path.stat().st_size,
            "sha256": staged_sha256,
            "staged_sha256": staged_sha256,
            "sheet_role_policy": compact_role_report,
        }
        if preflight_report is not None:
            manifest_item["workbook_preflight"] = preflight_report
        manifest.append(manifest_item)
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


def _workbook_runtime_v2_enabled() -> bool:
    return os.getenv("DF_PROCESSING_SDK_WORKBOOK_RUNTIME_V2", "1").strip().casefold() in {
        "1",
        "true",
        "yes",
        "on",
        "enabled",
    }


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


def _build_input_formula_graphs(
    manifest: list[dict[str, Any]],
) -> tuple[list[WorkbookFormulaGraph], dict[str, Any]]:
    graphs: list[WorkbookFormulaGraph] = []
    errors: list[dict[str, str]] = []
    for item in manifest:
        path = Path(str(item.get("workspace_path") or ""))
        if path.suffix.casefold() not in {".xlsx", ".xlsm", ".xltx", ".xltm"}:
            continue
        try:
            graphs.append(build_workbook_formula_graph(path))
        except Exception as exc:
            errors.append(
                {
                    "workbook_path": str(path),
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
    report = {
        "schema_version": "dataflow.processing.input_formula_graphs.v1",
        "graphs": [graph.model_dump(mode="json") for graph in graphs],
        "errors": errors,
        "valid": not errors,
        "recalculation_policy": (
            "formula structure and dependencies are extracted offline; values remain unknown "
            "without an Excel-compatible calculation engine"
        ),
    }
    return graphs, report


def _compact_input_formula_graphs(graphs: list[WorkbookFormulaGraph]) -> list[dict[str, Any]]:
    return [
        {
            "workbook": Path(graph.workbook_path).name,
            "formula_cell_count": len(graph.formula_cells),
            "dependency_edge_count": len(graph.dependency_edges),
            "circular_components": graph.circular_components,
            "formula_patterns": [
                {
                    "cell": cell.cell_id,
                    "normalized_formula": cell.normalized_formula,
                    "references": cell.references[:12],
                }
                for cell in graph.formula_cells[:80]
            ],
            "recalculation_status": graph.recalculation_status,
        }
        for graph in graphs
    ]


def _operation_graph_targets(payload: SDKProcessingPayload) -> list[Any]:
    if payload.operation_graph is None:
        return []
    return [
        target
        for node in payload.operation_graph.nodes
        for target in node.targets
    ]


def _validate_attempt_formulas(
    *,
    payload: SDKProcessingPayload,
    public_task: str,
    output_dir: Path,
    input_formula_graphs: list[WorkbookFormulaGraph],
    evidence_store: WorkbookEvidenceStore | None = None,
) -> dict[str, Any]:
    workbook_outputs = [
        path
        for path in _find_artifacts(output_dir)
        if path.suffix.casefold() in {".xlsx", ".xlsm", ".xltx", ".xltm"}
    ]
    topology_report = _validate_attempt_formula_topology(
        workbook_outputs=workbook_outputs,
        input_formula_graphs=input_formula_graphs,
        evidence_store=evidence_store,
    )
    topology_hard_issues = list(topology_report.get("hard_issues") or [])
    topology_advisories = list(topology_report.get("advisories") or [])
    if payload.task_formula_graph is None:
        return {
            "schema_version": "dataflow.processing.formula_validation.v1",
            "applicable": bool(topology_report.get("applicable")),
            "valid": not topology_hard_issues,
            "hard_issues": topology_hard_issues,
            "repair_issues": [],
            "advisories": [
                {
                    "code": "task_formula_graph_not_submitted",
                    "runtime_disposition": "shadow",
                    "message": "No model-grounded task formula graph was submitted for this attempt.",
                },
                *topology_advisories,
            ],
            "formula_topology_delta": topology_report.get("formula_topology_delta"),
        }
    if len(workbook_outputs) != 1:
        report = FormulaValidationReport(
            valid=True,
            hard_issues=topology_hard_issues,
            advisories=[
                {
                    "code": "formula_candidate_workbook_ambiguous",
                    "runtime_disposition": "shadow",
                    "workbook_count": len(workbook_outputs),
                    "message": "Formula validation requires exactly one candidate workbook.",
                },
                *topology_advisories,
            ],
        ).model_dump(mode="json") | {"applicable": True}
        report["formula_topology_delta"] = topology_report.get("formula_topology_delta")
        return report
    targets = _operation_graph_targets(payload)
    if not targets:
        report = FormulaValidationReport(
            valid=True,
            hard_issues=topology_hard_issues,
            advisories=[
                {
                    "code": "formula_graph_missing_target_bindings",
                    "runtime_disposition": "shadow",
                    "message": (
                        "The optional model-authored formula graph cannot be bound "
                        "without operation targets; candidate acceptance is unchanged."
                    ),
                },
                *topology_advisories,
            ],
        ).model_dump(mode="json") | {"applicable": True}
        report["formula_topology_delta"] = topology_report.get("formula_topology_delta")
        return report
    try:
        candidate_graph = build_workbook_formula_graph(workbook_outputs[0])
        source_graph = input_formula_graphs[0] if input_formula_graphs else candidate_graph
        binding_graph = build_formula_binding_graph(
            payload.task_formula_graph,
            targets=targets,
            workbook_graph=source_graph,
        )
        report = validate_formula_bindings(
            public_task=public_task,
            task_graph=payload.task_formula_graph,
            binding_graph=binding_graph,
            candidate_graph=candidate_graph,
        ).model_dump(mode="json")
        report["applicable"] = True
        report["binding_graph"] = binding_graph.model_dump(mode="json")
        report["candidate_formula_graph"] = candidate_graph.model_dump(mode="json")
        report["hard_issues"] = [
            *topology_hard_issues,
            *list(report.get("hard_issues") or []),
        ]
        report["advisories"] = [
            *list(report.get("advisories") or []),
            *topology_advisories,
        ]
        report["formula_topology_delta"] = topology_report.get("formula_topology_delta")
        report["valid"] = bool(report.get("valid") and not topology_hard_issues)
        return report
    except Exception as exc:
        report = FormulaValidationReport(
            valid=True,
            hard_issues=topology_hard_issues,
            repair_issues=[
                {
                    "code": "formula_validation_runtime_error",
                    "runtime_disposition": "repair",
                    "message": f"{type(exc).__name__}: {exc}",
                }
            ],
            advisories=topology_advisories,
        ).model_dump(mode="json") | {"applicable": True}
        report["formula_topology_delta"] = topology_report.get("formula_topology_delta")
        return report


def _validate_attempt_formula_topology(
    *,
    workbook_outputs: list[Path],
    input_formula_graphs: list[WorkbookFormulaGraph],
    evidence_store: WorkbookEvidenceStore | None = None,
) -> dict[str, Any]:
    """Apply the same objective cycle policy at the direct-final boundary."""

    source_workbooks = [
        Path(graph.workbook_path)
        for graph in input_formula_graphs
        if Path(graph.workbook_path).is_file()
    ]
    if len(workbook_outputs) != 1:
        return {
            "applicable": False,
            "hard_issues": [],
            "advisories": [],
            "formula_topology_delta": None,
        }
    candidate = workbook_outputs[0]
    exact_sources = [
        source
        for source in source_workbooks
        if source.name.casefold() == candidate.name.casefold()
    ]
    source = (
        exact_sources[0]
        if len(exact_sources) == 1
        else source_workbooks[0]
        if len(source_workbooks) == 1
        else None
    )
    if source is None:
        return {
            "applicable": False,
            "hard_issues": [],
            "advisories": [
                {
                    "code": "formula_topology_source_ambiguous",
                    "runtime_disposition": "shadow",
                    "message": "No unique source workbook could be paired with the candidate.",
                }
            ],
            "formula_topology_delta": None,
        }

    delta = (evidence_store or WorkbookEvidenceStore()).compare_formula_topology(source, candidate)
    hard_issues: list[dict[str, Any]] = []
    if delta.get("hard_blocking_new_cycles"):
        for component in delta.get("new_cycle_components") or []:
            cells = [str(cell) for cell in component]
            hard_issues.append(
                {
                    "code": "new_static_formula_cycle",
                    "runtime_disposition": "hard_block",
                    "cells": cells,
                    "message": (
                        "Candidate introduced a static formula cycle into an acyclic "
                        "source workbook, or while iterative calculation is disabled."
                    ),
                    "authority": "exact_source_candidate_formula_topology",
                }
            )
    advisories: list[dict[str, Any]] = []
    if not delta.get("applicable"):
        advisories.append(
            {
                "code": "formula_topology_comparison_unknown",
                "runtime_disposition": "shadow",
                "message": str(delta.get("reason") or "formula topology unavailable")[:500],
            }
        )
    elif delta.get("new_cycle_count") and not hard_issues:
        advisories.append(
            {
                "code": "new_static_formula_cycle_nonblocking",
                "runtime_disposition": "shadow",
                "message": (
                    "A new static cycle was observed inside a source workbook that was "
                    "already circular and remains explicitly iterative."
                ),
            }
        )
    return {
        "applicable": bool(delta.get("applicable")),
        "hard_issues": hard_issues,
        "advisories": advisories,
        "formula_topology_delta": delta,
    }


def _validate_attempt_workbook_artifact_diff(
    *,
    payload: SDKProcessingPayload,
    manifest: list[dict[str, Any]],
    output_dir: Path,
) -> dict[str, Any]:
    targets = [
        target
        for target in _operation_graph_targets(payload)
        if target.authorizes_write_scope
    ]
    workbook_inputs = [
        Path(str(item.get("workspace_path") or ""))
        for item in manifest
        if Path(str(item.get("workspace_path") or "")).suffix.casefold()
        in {".xlsx", ".xlsm", ".xltx", ".xltm"}
    ]
    workbook_outputs = [
        path
        for path in _find_artifacts(output_dir)
        if path.suffix.casefold() in {".xlsx", ".xlsm", ".xltx", ".xltm"}
    ]
    if not workbook_inputs and not workbook_outputs:
        return WorkbookArtifactDiffReport(applicable=False, valid=True).model_dump(mode="json")
    if len(workbook_inputs) != 1 or len(workbook_outputs) != 1:
        return WorkbookArtifactDiffReport(
            applicable=False,
            valid=True,
            repair_issues=(
                [
                    {
                        "code": "workbook_artifact_pair_ambiguous",
                        "runtime_disposition": "repair",
                        "input_count": len(workbook_inputs),
                        "output_count": len(workbook_outputs),
                        "message": (
                            "Typed workbook preservation needs one public input and one candidate; "
                            "bind file-level targets explicitly for multi-workbook tasks."
                        ),
                    }
                ]
                if targets
                else []
            ),
        ).model_dump(mode="json")
    try:
        return review_workbook_artifact_diff(
            public_input=workbook_inputs[0],
            candidate=workbook_outputs[0],
            targets=targets,
        ).model_dump(mode="json")
    except Exception as exc:
        return WorkbookArtifactDiffReport(
            applicable=False,
            valid=True,
            repair_issues=[
                {
                    "code": "workbook_artifact_diff_runtime_error",
                    "runtime_disposition": "repair",
                    "message": f"{type(exc).__name__}: {exc}",
                }
            ],
        ).model_dump(mode="json")


def _workspace_inputs_unchanged(manifest: list[dict[str, Any]]) -> bool:
    for item in manifest:
        path = Path(str(item.get("workspace_path") or ""))
        expected = str(item.get("sha256") or "")
        if not path.is_file() or not expected or _sha256_file(path) != expected:
            return False
    return True


def _authorized_validation_valid(report: dict[str, Any]) -> bool:
    """Only central-policy hard failures may reject a completed candidate."""

    stack: list[Any] = [report]
    while stack:
        value = stack.pop()
        if isinstance(value, dict):
            if value.get("runtime_disposition") == "hard_block":
                return False
            stack.extend(value.values())
        elif isinstance(value, list):
            stack.extend(value)
    return True


def _candidate_execution_evidence_valid(
    candidate_probe_validation: dict[str, Any],
    *,
    outer_execution_ok: bool,
    output_contract_passed: bool,
    input_unchanged: bool,
) -> bool:
    """Accept either inner-probe or final-runtime proof of the same submitted script.

    The candidate probe is an optional observation loop. A missing inner match
    must not veto a script that the final runtime itself executed successfully
    and whose output/input contracts passed. Semantic correctness remains out
    of scope; the other deterministic workbook gates still apply separately.
    """

    return bool(
        not candidate_probe_validation.get("probe_used")
        or candidate_probe_validation.get("execution_verified")
        or (
            outer_execution_ok
            and output_contract_passed
            and input_unchanged
        )
    )


def _publish_selected_candidate(
    submission: dict[str, Any],
    *,
    attempt_dir: Path,
    output_dir: Path,
) -> PythonExecutionResult:
    """Publish an already executed candidate without running its script.

    Candidate output is copied through a private staging directory and only
    moved into the attempt output after every file has passed the identity
    recorded by ``CandidateProbeSession``.  A publication failure is a
    runtime failure, not a reason to call the model or execute the candidate
    again.
    """

    if not submission.get("valid"):
        return PythonExecutionResult(1, "", "candidate submission is not valid", [], [])
    refs = [item for item in submission.get("artifact_refs") or [] if isinstance(item, dict)]
    if not refs:
        return PythonExecutionResult(1, "", "candidate submission has no artifacts", [], [])
    staging_raw = attempt_dir / ".stg"
    target_raw = output_dir
    attempt_raw = attempt_dir
    if any(_is_linklike(path) for path in (attempt_raw, target_raw, staging_raw) if path.exists()):
        return PythonExecutionResult(1, "", "candidate publication path is a link", [], [])
    staging = staging_raw.resolve()
    target = target_raw.resolve()
    attempt_root = attempt_raw.resolve()
    if attempt_root not in staging.parents or attempt_root not in target.parents:
        return PythonExecutionResult(1, "", "candidate publication path escaped attempt", [], [])
    source_root_raw = Path(str(submission.get("output_dir") or ""))
    if _is_linklike(source_root_raw) or not source_root_raw.is_dir():
        return PythonExecutionResult(1, "", "candidate source output directory is unavailable", [], [])
    source_root = source_root_raw.resolve()

    # A worker may be interrupted after the directory replacement but before
    # the caller records the completion.  If the same candidate is recovered,
    # verify the marker and target bytes and return the existing publication
    # without deleting/re-copying it.  This is an idempotent publication fast
    # path, not a new execution or a semantic choice.
    marker = attempt_dir / "publication.complete"
    if marker.is_file() and target_raw.is_dir() and not _is_linklike(target_raw):
        try:
            marker_payload = json.loads(marker.read_text(encoding="utf-8"))
            expected_names = [str(ref.get("name") or "") for ref in refs]
            if (
                marker_payload.get("candidate_id")
                == str(submission.get("candidate_id") or "")
                and marker_payload.get("artifact_names") == expected_names
            ):
                existing: list[str] = []
                for ref in refs:
                    name = str(ref.get("name") or "")
                    target_file_raw = target_raw / name
                    if _is_linklike(target_file_raw):
                        raise ValueError("published artifact path is a link")
                    target_file = target_file_raw.resolve()
                    if target not in target_file.parents or not target_file.is_file():
                        raise FileNotFoundError(target_file)
                    expected = str(ref.get("sha256") or "")
                    with target_file.open("rb") as stream:
                        actual = hashlib.file_digest(stream, "sha256").hexdigest()
                    if expected and actual != expected:
                        raise ValueError("published artifact identity changed")
                    existing.append(str(target_file))
                return PythonExecutionResult(
                    0,
                    "candidate publication already complete; reused existing bytes\n",
                    "",
                    [],
                    existing,
                )
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            # A stale/incomplete marker is not evidence of a valid publication;
            # continue through the normal verified staging path below.
            pass
    if staging.exists():
        if _is_linklike(staging_raw) or attempt_root not in staging.resolve().parents:
            return PythonExecutionResult(1, "", "unsafe publication staging path", [], [])
        shutil.rmtree(staging)
    staging.mkdir(parents=True, exist_ok=False)
    published: list[str] = []
    try:
        for ref in refs:
            name = str(ref.get("name") or "")
            source_raw = Path(str(ref.get("path") or ""))
            if not name or Path(name).name != name or any(part in name for part in ("/", "\\")):
                raise ValueError(f"invalid candidate artifact name: {name!r}")
            if _is_linklike(source_raw):
                raise ValueError(f"candidate artifact path is a link: {name}")
            source = source_raw.resolve()
            if not source.is_file():
                raise FileNotFoundError(source)
            if source_root not in source.parents:
                raise ValueError(f"candidate artifact path escaped source output: {name}")
            expected = str(ref.get("sha256") or "")
            with source.open("rb") as stream:
                actual = hashlib.file_digest(stream, "sha256").hexdigest()
            if expected and actual != expected:
                raise ValueError(f"candidate artifact identity changed: {name}")
            destination_raw = staging / name
            if _is_linklike(destination_raw):
                raise ValueError(f"candidate staging path is a link: {name}")
            destination = destination_raw.resolve()
            if staging not in destination.parents:
                raise ValueError(f"candidate artifact path escaped staging: {name}")
            shutil.copy2(source, destination)
            with destination.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != actual:
                    raise ValueError(f"published artifact verification failed: {name}")
            published.append(str((target / name).resolve()))
        if target.exists():
            if _is_linklike(target_raw) or attempt_root not in target.parents:
                raise ValueError("unsafe candidate output directory")
            shutil.rmtree(target)
        os.replace(staging, target)
        marker = attempt_dir / "publication.complete"
        marker.write_text(
            json.dumps(
                {
                    "schema_version": "dataflow.processing.candidate_publication.v1",
                    "candidate_id": str(submission.get("candidate_id") or ""),
                    "artifact_names": [Path(path).name for path in published],
                    "execution_origin": "candidate_reuse",
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
    except Exception as exc:
        if staging.exists():
            try:
                shutil.rmtree(staging)
            except OSError:
                pass  # The primary publication error owns the failure.
        return PythonExecutionResult(
            1,
            "",
            f"candidate publication failed: {type(exc).__name__}: {exc}",
            [],
            [],
            execution_event=(make_execution_event(
                stage="publication", code="candidate_publication_io_failed", state="failed",
                origin="external_infrastructure", model_actionable=False,
                effects={"request": "unknown", "session": "durable_candidate", "script": "durable_candidate"},
                recovery_action="resume_publication",
                cause_evidence={"exception_type": type(exc).__name__, "candidate_id": submission.get("candidate_id")},
                safe_to_retry=not staging.exists(),
            ) if isinstance(exc, OSError) else {}),
        )
    return PythonExecutionResult(
        0,
        "candidate publication reused an executed artifact; submission intent is recorded separately\n",
        "",
        [],
        published,
    )


def _model_confirmed_submission(
    payload: SDKProcessingPayload,
    candidate_probe_report: dict[str, Any],
    *,
    completion_origin: str,
) -> bool:
    """Distinguish explicit model completion from runtime artifact recovery.

    A complete ``final_script`` is an explicit model submission even when it
    does not consume an inner candidate slot.  A valid ``selected_candidate_id``
    is recorded by the candidate session as ``model_submission``.  Generic
    runtime recovery remains excluded.  The one exception is a persisted
    ``run_python.finish`` terminal event: that is already model intent even
    when publication resumes after a provider interruption.
    """

    terminal_event = candidate_probe_report.get("submission_event")
    if isinstance(terminal_event, dict):
        terminal_source = str(terminal_event.get("source") or "")
        terminal_status = str(terminal_event.get("status") or "")
        terminal_candidate = str(terminal_event.get("candidate_id") or "")
        if (
            terminal_source.startswith("run_python.finish")
            and terminal_status in {"ready", "consumed"}
            and terminal_candidate
        ):
            # A provider interruption after a validated finish event does not
            # erase the model's own terminal action.  This branch is narrower
            # than generic artifact recovery and never promotes edit-only
            # files or an arbitrary last candidate.
            return True
    if completion_origin != "primary_model":
        return False
    selection_source = str(candidate_probe_report.get("selection_source") or "")
    if selection_source == "runtime_recovery" or candidate_probe_report.get(
        "recovery_selected_candidate_id"
    ):
        return False
    if selection_source == "model_submission" or candidate_probe_report.get(
        "model_selected_candidate_id"
    ):
        return True
    return bool(str(payload.final_script or "").strip())


def _should_repair_attempt(
    *,
    accepted: bool,
    candidate_infrastructure_unknown: bool,
    dual_initial_origin: str,
    dual_abstain_repair_in_flight: bool,
) -> bool:
    """Retry only when the runtime has rejected the candidate.

    Semantic reports may describe unresolved business meaning or missing optional
    model-grounded structure.  They remain useful diagnostics, but an already
    executed, readable, input-preserving candidate must not be regenerated merely
    because one of those reports contains a ``repair`` advisory.
    """

    return bool(
        not accepted
        and not candidate_infrastructure_unknown
        and not dual_initial_origin
        and not dual_abstain_repair_in_flight
    )


def _should_continue_outer_attempt(
    *,
    accepted: bool,
    repair_authorized: bool,
) -> bool:
    """Continue only after an objective runtime rejection."""

    return bool(not accepted and repair_authorized)


def _shadow_hygiene_report(report: dict[str, Any]) -> dict[str, Any]:
    """Keep legacy script matchers observable without letting them rewrite code."""

    normalized = dict(report)
    issues: list[dict[str, Any]] = []
    for issue in report.get("issues") or []:
        if not isinstance(issue, dict):
            continue
        item = dict(issue)
        item["reported_severity"] = item.get("severity")
        item["severity"] = "shadow"
        item["runtime_disposition"] = "shadow"
        item["evidence_source"] = AuthoritySource.HEURISTIC_HYPOTHESIS.value
        item["patch_used_for_execution"] = False
        issues.append(item)
    normalized["issues"] = issues
    normalized["valid"] = True
    normalized["patched_script_used_for_execution"] = False
    normalized["policy"] = "legacy hygiene matchers are shadow diagnostics only"
    return normalized


def _disabled_legacy_report(component: str) -> dict[str, Any]:
    """Return a neutral audit record for a legacy diagnostic off the hot path."""

    return {
        "schema_version": "dataflow.sdk_legacy_shadow_diagnostic.v1",
        "component": component,
        "status": "disabled",
        "issues": [],
        "policy": (
            "legacy heuristic diagnostics are opt-in observability and have no "
            "production execution or acceptance authority"
        ),
    }


def _failed_legacy_report(component: str, exc: Exception) -> dict[str, Any]:
    """Isolate opt-in diagnostic failures from the production task result."""

    logger.warning("legacy shadow diagnostic %s failed: %s: %s", component, type(exc).__name__, exc)
    report = _disabled_legacy_report(component)
    report.update(
        {
            "status": "diagnostic_error",
            "error": f"{type(exc).__name__}: {exc}",
        }
    )
    return report


def _find_artifacts(output_dir: Path) -> list[Path]:
    return [path for path in output_dir.rglob("*") if path.is_file()]


def _compile_workbook_semantic_contracts(
    *,
    manifest: list[dict[str, Any]],
    task_objective: str,
    workbook_task_contract: dict[str, Any],
    public_profile: dict[str, Any],
) -> tuple[list[WorkbookSemanticContract], dict[str, Any]]:
    report: dict[str, Any] = {
        "schema_version": "dataflow.sdk_workbook_semantic_compilation.v1",
        "enabled": workbook_semantic_engine_enabled(),
        "contracts": [],
        "errors": [],
    }
    if not report["enabled"]:
        return [], report
    contracts: list[WorkbookSemanticContract] = []
    workbook_items = [
        item
        for item in manifest
        if Path(str(item.get("workspace_path") or "")).suffix.lower() in {".xlsx", ".xlsm", ".xltx", ".xltm"}
    ]
    for item in workbook_items:
        path = Path(str(item["workspace_path"]))
        input_index = int(item.get("input_index") or 0)
        input_profile = next(
            (
                profile
                for profile in public_profile.get("inputs") or []
                if isinstance(profile, dict)
                and int(profile.get("input_index") or 0) == input_index
            ),
            None,
        )
        try:
            contract = compile_workbook_semantics(
                public_input=path,
                instruction=task_objective,
                public_profile=input_profile,
                workbook_task_contract=workbook_task_contract,
            )
            contracts.append(contract)
            report["contracts"].append(contract.to_dict())
        except Exception as exc:
            report["errors"].append(
                {
                    "public_input": str(path),
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
    report["valid"] = not report["errors"]
    return contracts, report


def _semantic_contracts_require_model_grounding(
    contracts: list[WorkbookSemanticContract],
) -> bool:
    return any(
        "public_operation_intent_requires_model_grounding" in contract.warnings
        for contract in contracts
    )


def _finalize_workbook_semantics(
    *,
    contracts: list[WorkbookSemanticContract],
    output_dir: Path,
    task_objective: str,
    model_task_contract: dict[str, Any] | None = None,
    model_operation_plan: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if not workbook_semantic_engine_enabled() or not contracts:
        return {}
    candidates = [
        path
        for path in _find_artifacts(output_dir)
        if path.suffix.lower() in {".xlsx", ".xlsm"}
    ]
    if len(contracts) != 1 or len(candidates) != 1:
        return {
            "schema_version": "dataflow.sdk_bounded_local_repair.v1",
            "applicable": False,
            "committed": False,
            "commit_reason": "ambiguous_public_input_candidate_pair",
            "warnings": [
                {
                    "code": "workbook_semantic_transaction_not_applicable",
                    "public_input_count": len(contracts),
                    "candidate_count": len(candidates),
                    "message": (
                        "The local one-input/one-output transaction verifier is not "
                        "applicable; the normal workbook evidence checks remain active."
                    ),
                }
            ],
        }
    contract, intent_reconciliation = reconcile_workbook_operation_intent(
        contracts[0],
        instruction=task_objective,
        model_task_contract=model_task_contract,
        model_operation_plan=model_operation_plan,
    )
    candidate = candidates[0]
    public_input = Path(contract.public_input)
    try:
        initial = validate_workbook_transaction(
            public_input=public_input,
            candidate=candidate,
            instruction=task_objective,
            contract=contract,
        )
        result = run_bounded_local_repair(
            public_input=public_input,
            candidate=candidate,
            output_path=candidate,
            instruction=task_objective,
            contract=contract,
            initial_validation=initial,
        )
        result["applicable"] = True
        result["intent_reconciliation"] = intent_reconciliation
        return result
    except Exception as exc:
        return {
            "schema_version": "dataflow.sdk_bounded_local_repair.v1",
            "applicable": False,
            "committed": False,
            "commit_reason": "semantic_transaction_runtime_error",
            "warnings": [
                {
                    "code": "workbook_semantic_transaction_runtime_error",
                    "message": f"{type(exc).__name__}: {exc}",
                }
            ],
            "intent_reconciliation": intent_reconciliation,
        }


def _artifact_hashes(output_dir: Path) -> dict[str, str]:
    return {str(path): _sha256_file(path) for path in _find_artifacts(output_dir)}


def _runtime_accepts(
    execution: PythonExecutionResult,
    output_dir: Path,
    *,
    modality: str,
    expected_csv_name: str = "gt.csv",
    required_names: tuple[str, ...] = (),
    minimum_count: int = 1,
) -> bool:
    return _output_artifact_contract_report(
        execution=execution,
        output_dir=output_dir,
        modality=modality,
        expected_csv_name=expected_csv_name,
        required_names=required_names,
        minimum_count=minimum_count,
    ).get("status") == "passed"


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


@lru_cache(maxsize=128)
def _validate_complete_csv(path_text: str, content_sha256: str) -> int:
    """Bounded-memory validation cached by exact file content, not filename."""
    path = Path(path_text)
    rows = 0
    with pd.read_csv(path, chunksize=65536, on_bad_lines="error") as chunks:
        for frame in chunks:
            if len(frame.columns) == 0:
                raise ValueError("CSV has no columns")
            rows += len(frame)
    if _sha256_file(path) != content_sha256:
        raise ValueError("CSV changed during delivery validation")
    return rows


def _output_artifact_contract_report(
    *,
    execution: PythonExecutionResult,
    output_dir: Path,
    modality: str,
    expected_csv_name: str = "gt.csv",
    required_names: tuple[str, ...] = (),
    minimum_count: int = 1,
) -> dict[str, Any]:
    artifacts = _find_artifacts(output_dir)
    artifact_names = [path.name for path in artifacts]
    normalized_modality = str(modality or "").strip().casefold()
    if normalized_modality in {"workbook", "excel"}:
        normalized_modality = "xlsx"
    expected_suffixes = {
        "xlsx": {".xlsx", ".xlsm", ".xltx", ".xltm"},
        "csv": {".csv"},
        "any": None,
    }.get(normalized_modality, {".csv"})
    relevant = [
        path
        for path in artifacts
        if expected_suffixes is None or path.suffix.casefold() in expected_suffixes
    ]
    validations: list[dict[str, Any]] = []
    for path in relevant:
        readable = False
        error = ""
        try:
            if path.stat().st_size <= 0:
                raise ValueError("empty artifact")
            suffix = path.suffix.casefold()
            if suffix == ".csv":
                # Delivery validation must consume every record, not a preview.
                # Chunking bounds memory; malformed later rows remain errors.
                _validate_complete_csv(str(path.resolve()), _sha256_file(path))
            elif suffix in {".xlsx", ".xlsm", ".xltx", ".xltm"}:
                validate_workbook_package(path)
                workbook = load_workbook(path, read_only=True, data_only=False, keep_links=False)
                try:
                    if not workbook.sheetnames:
                        raise ValueError("workbook has no worksheets")
                finally:
                    workbook.close()
            readable = True
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
        validations.append(
            {
                "name": path.name,
                "size_bytes": path.stat().st_size if path.exists() else 0,
                "readable": readable,
                "error": error,
            }
        )
    valid_names = {
        str(item["name"])
        for item in validations
        if item.get("readable") is True
    }
    required = tuple(dict.fromkeys(str(name).strip() for name in required_names if str(name).strip()))
    missing_required = [name for name in required if name not in valid_names]
    modality_matches = bool(relevant)
    output_readable = len(valid_names) >= max(1, int(minimum_count))
    expected_primary = (
        "workbook artifact (.xlsx/.xlsm/.xltx/.xltm)"
        if normalized_modality == "xlsx"
        else "readable output artifact"
        if normalized_modality == "any"
        else expected_csv_name
    )
    accepted_patterns = (
        ["*.xlsx", "*.xlsm", "*.xltx", "*.xltm"]
        if normalized_modality == "xlsx"
        else ["*"]
        if normalized_modality == "any"
        else ["*.csv"]
    )
    if not execution.ok:
        recoverable_artifacts = [
            str(path.resolve())
            for path in relevant
            if path.name in valid_names
        ]
        if output_readable and not missing_required:
            return {
                "schema_version": "dataflow.sdk_output_artifact_contract.v1",
                "status": "recoverable",
                "reason": "readable_artifact_preserved_after_nonzero_exit",
                "execution_returncode": execution.returncode,
                "expected_primary": expected_primary,
                "observed_artifacts": artifact_names,
                "output_present": True,
                "output_readable": True,
                "modality_matches": modality_matches,
                "required_names": list(required),
                "artifact_validations": validations,
                "accepted_artifacts": recoverable_artifacts,
                "acceptance_policy": (
                    "retained for explicit fallback and local repair; process failure remains "
                    "blocking and this report does not mark the attempt successful"
                ),
            }
        return {
            "schema_version": "dataflow.sdk_output_artifact_contract.v1",
            "status": "skipped",
            "reason": "execution_failed_before_output_contract",
            "execution_returncode": execution.returncode,
            "expected_primary": expected_primary,
            "observed_artifacts": artifact_names,
            "output_present": bool(artifacts),
            "output_readable": output_readable,
            "modality_matches": modality_matches,
            "artifact_validations": validations,
            "accepted_artifacts": [],
        }
    if output_readable and not missing_required:
        accepted_artifacts = [
            str(path.resolve())
            for path in relevant
            if path.name in valid_names
        ]
        return {
            "schema_version": "dataflow.sdk_output_artifact_contract.v1",
            "status": "passed",
            "expected_primary": expected_primary,
            "accepted_patterns": accepted_patterns,
            "observed_artifacts": artifact_names,
            "output_present": bool(artifacts),
            "output_readable": True,
            "modality_matches": modality_matches,
            "required_names": list(required),
            "artifact_validations": validations,
            "accepted_artifacts": accepted_artifacts,
        }
    code = (
        "missing_required_output_artifact"
        if missing_required
        else "unreadable_output_artifact"
        if relevant
        else "output_modality_mismatch"
        if artifacts
        else "missing_output_artifact"
    )
    return {
        "schema_version": "dataflow.sdk_output_artifact_contract.v1",
        "status": "fail",
        "code": code,
        "message": (
            "The generated script exited successfully but did not write enough readable "
            "artifacts satisfying the caller-owned output contract."
        ),
        "severity": "blocking",
        "repair_scope": "output_path",
        "expected_primary": expected_primary,
        "accepted_patterns": accepted_patterns,
        "observed_artifacts": artifact_names,
        "output_present": bool(artifacts),
        "output_readable": output_readable,
        "modality_matches": modality_matches,
        "required_names": list(required),
        "missing_required_names": missing_required,
        "artifact_validations": validations,
        "accepted_artifacts": [],
        "execution_returncode": execution.returncode,
    }


def _pre_execution_script_guard(
    script_path: str | Path,
    *,
    task_objective: str = "",
    tabular_ir: dict[str, Any] | None = None,
    workbook_task_contract: dict[str, Any] | None = None,
    authorized_write_targets: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    script = Path(script_path)
    issues: list[dict[str, Any]] = []
    shadow_diagnostics: list[dict[str, Any]] = []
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
            shadow_diagnostics.append(
                {
                    "code": "future_intent_solution_script",
                    "message": (
                        "Generated solution is plan-only or future-intent prose instead of a complete "
                        "runnable Python script."
                    ),
                    "severity": "shadow",
                    "runtime_disposition": "shadow",
                    "evidence_source": AuthoritySource.HEURISTIC_HYPOTHESIS.value,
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
                    authorized_write_targets=authorized_write_targets,
                )
            )
    return {
        "schema_version": "dataflow.sdk_pre_execution_script_guard.v1",
        "valid": not issues,
        "issues": issues,
        "shadow_diagnostics": shadow_diagnostics,
        "policy": (
            "block only missing/blank scripts and statically proven destructive workbook writes; "
            "plan-like language is diagnostic until execution and artifact checks provide facts"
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


def _execution_gate_guard_report(
    guard_report: dict[str, Any],
    gate: dict[str, Any],
) -> dict[str, Any]:
    """Add a physical cleanup admission fact without judging the script.

    Candidate/repair execution and direct ``final_script`` execution share
    one physical Excel safety gate.  A blocked gate is not a semantic script
    failure and must not be fed back as a model repair error; it simply keeps
    the process from starting until the lifecycle owner confirms cleanup.
    """

    result = dict(guard_report or {})
    issues = list(result.get("issues") or [])
    issues.append(
        {
            "code": "physical_execution_blocked_until_cleanup",
            "message": (
                "Execution was not started because the previous physical workbook "
                "attempt has no confirmed cleanup proof."
            ),
            "severity": "blocking",
            "repair_scope": "runtime_cleanup_confirmation",
            "source": "execution_gate",
            "model_actionable": False,
            "execution_gate": dict(gate),
        }
    )
    result["issues"] = issues
    result["valid"] = False
    result["execution_gate"] = dict(gate)
    result["policy"] = (
        str(result.get("policy") or "")
        + " Physical execution also requires an explicit cleanup admission."
    ).strip()
    return result


def _candidate_submission_guard_report(
    *,
    candidate_id: str,
    failure: dict[str, Any] | None,
) -> dict[str, Any]:
    """Represent an invalid publication action without pretending it was code.

    A selected candidate is an already executed artifact, not a new script.
    Therefore the ordinary script guard must not turn an invalid selection
    into ``empty_solution_script``.  The action remains a blocking runtime
    fact, while its candidate-local details stay available to the repair path.
    """

    details = dict(failure) if isinstance(failure, dict) else {}
    message = str(
        details.get("message")
        or "the model-selected candidate failed publication validation; no script was executed"
    )[:800]
    issue = {
        "code": "candidate_submission_rejected",
        "message": message,
        "severity": "blocking",
        "repair_scope": "completion_action",
        "source": "candidate_submission",
    }
    return {
        "schema_version": "dataflow.sdk_pre_execution_script_guard.v1",
        "valid": False,
        "issues": [issue],
        "shadow_diagnostics": [],
        "candidate_submission": {
            "candidate_id": str(candidate_id or ""),
            "failure": details,
            "script_guard_applied": False,
        },
        "policy": (
            "invalid candidate publication is recorded as a completion-action failure; "
            "no empty script is synthesized and no candidate is reexecuted"
        ),
    }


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
        "accepted_after_reflection_guard": bool(accepted_before_reflection_guard),
        "reflection_broadness_valid": reflection_broadness_report.get("valid") is True,
        "blocking_stop_reasons": [],
        "repair_stop_reasons": blocking_stop_reasons,
        "policy": (
            "reflection heuristics may stop or narrow another repair, but cannot reject an "
            "already executed candidate"
        ),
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


def _provider_error_text(attempt: AttemptResult) -> str:
    execution_result = attempt.execution_result or {}
    return "\n".join(
        (
            str(attempt.payload_summary or ""),
            str(execution_result.get("stderr") or ""),
            str(execution_result.get("error") or ""),
        )
    ).casefold()


def _permanent_provider_error_attempt(attempt: AttemptResult) -> bool:
    text = _provider_error_text(attempt)
    patterns = (
        "401 unauthorized",
        "403 forbidden",
        "authentication failed",
        "failed to authenticate",
        "invalid api key",
        "token revoked",
        "token has been invalidated",
        "insufficient quota",
        "quota exhausted",
        "quota is not enough",
        "token quota",
        "no available accounts",
        "model not found",
        "unsupported model",
        "pricing restriction",
        "task budget exhausted",
        "task budget accounting unavailable",
    )
    return any(pattern in text for pattern in patterns)


def _permanent_provider_error_text(text: str) -> bool:
    """Classify a provider exception without constructing a fake attempt."""

    lowered = str(text or "").casefold()
    return any(
        pattern in lowered
        for pattern in (
            "401 unauthorized",
            "403 forbidden",
            "authentication failed",
            "failed to authenticate",
            "invalid api key",
            "token revoked",
            "token has been invalidated",
            "insufficient quota",
            "quota exhausted",
            "quota is not enough",
            "token quota",
            "no available accounts",
            "model not found",
            "unsupported model",
            "pricing restriction",
            "task budget exhausted",
            "task budget accounting unavailable",
        )
    )


def _provider_request_event(
    *,
    task_id: Any,
    ordinal: int,
    elapsed_ms: int,
    started_at_unix_ms: int,
    ended_at_unix_ms: int,
    error: BaseException,
    action: str,
    recovery_used: int,
    recovery_budget: int,
    consecutive_failures: int,
) -> dict[str, Any]:
    """Return a bounded provider-boundary diagnostic, never a fake attempt.

    The event deliberately records usage as unknown when the provider did not
    return a complete usage object.  It contains no prompt, manifest, API key,
    or raw streamed output, so persistence is safe for an audit directory.
    """

    text = f"{type(error).__name__}: {error}".replace("\r", " ").replace("\n", " ")
    text = re.sub(r"(?i)sk-[A-Za-z0-9_-]+", "<redacted-key>", text)
    text = re.sub(r"(?i)(authorization|api[_ -]?key)\s*[:=]\s*[^ ,;]+", r"\1=<redacted>", text)
    text = text[:600]
    return {
        "schema_version": "dataflow.processing.provider_request_event.v1",
        "event_id": f"provider-request-{ordinal:03d}",
        "task_id": str(task_id),
        "request_id": None,
        "session_id": None,
        "recovery_ordinal": ordinal,
        "stage": "provider_query",
        "status": action,
        "started_at_unix_ms": int(started_at_unix_ms),
        "ended_at_unix_ms": int(ended_at_unix_ms),
        "elapsed_ms": max(0, int(elapsed_ms)),
        "exception_type": type(error).__name__,
        "error": text,
        "partial_output": None,
        "tool_side_effects_observed": None,
        "usage_complete": False,
        "cost_status": "unknown",
        "recovery_used": int(recovery_used),
        "recovery_budget": int(recovery_budget),
        "consecutive_failures": int(consecutive_failures),
        "accounting_policy": "provider did not return complete usage; no zero-cost claim",
    }


def _transient_provider_error_attempt(attempt: AttemptResult) -> bool:
    if _permanent_provider_error_attempt(attempt):
        return False
    text = _provider_error_text(attempt)
    return (
        (attempt.execution_result or {}).get("returncode")
        in {124, "124", 124.0, "124.0"}
        or any(
            pattern in text
            for pattern in (
                "timed out",
                "timeout",
                "429",
                "503",
                "rate limit",
                "overloaded",
                "temporarily unavailable",
                "connection reset",
                "connection aborted",
            )
        )
    )


def _provider_runtime_error_extra_attempt_budget() -> int:
    try:
        return max(0, int(os.getenv("DF_PROCESSING_SDK_PROVIDER_ERROR_EXTRA_ATTEMPTS", "1")))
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


def _resolve_output_artifact_contract(
    task: Any,
    manifest: list[dict[str, Any]],
) -> tuple[str, tuple[str, ...], int]:
    contract = getattr(task, "output_artifact_contract", None)
    raw_kind = getattr(contract, "kind", "auto")
    kind = str(getattr(raw_kind, "value", raw_kind) or "auto").strip().casefold()
    required_names = tuple(getattr(contract, "required_names", ()) or ())
    minimum_count = max(1, int(getattr(contract, "minimum_count", 1) or 1))
    if kind == "auto":
        # Input format is a suggestion, not authority to reject a conversion.
        # Explicit names/counts remain binding. Bench adapters supply a typed
        # contract instead of depending on guessed filename/format requirements.
        return "any", required_names, minimum_count
    if kind == "workbook":
        return "xlsx", required_names, minimum_count
    if kind == "csv":
        return "csv", required_names, minimum_count
    if kind == "any":
        return "any", required_names, minimum_count
    raise ValueError(f"Unsupported output artifact kind: {kind}")


def _public_output_artifact_contract(
    *,
    modality: str,
    required_names: tuple[str, ...],
    minimum_count: int,
    default_output_name: str,
    authority: str = "caller",
    preferred_modality: str | None = None,
) -> dict[str, Any]:
    kind = {
        "xlsx": "workbook",
        "csv": "csv",
        "any": "any",
    }.get(modality, modality)
    accepted_extensions = {
        "xlsx": [".xlsx", ".xlsm", ".xltx", ".xltm"],
        "csv": [".csv"],
        "any": ["any readable file"],
    }.get(modality, [])
    preferred_name = Path(default_output_name or "").name
    preferred_suffix = Path(preferred_name).suffix.casefold()
    suggestion = preferred_modality if authority == "runtime_default" else modality
    if suggestion == "xlsx" and preferred_suffix not in {".xlsx", ".xlsm", ".xltx", ".xltm"}:
        preferred_name = "output.xlsx"
    elif suggestion == "csv" and preferred_suffix != ".csv":
        preferred_name = "gt.csv"
    return {
        "schema_version": "dataflow.processing.output_artifact_contract.v1",
        "authority": authority,
        "kind": kind,
        "modality": modality,
        "preferred_name": preferred_name,
        "required_names": list(required_names),
        "minimum_count": max(1, int(minimum_count)),
        "accepted_extensions": accepted_extensions,
        "filename_policy": (
            "required_names_exact"
            if required_names
            else "preferred_name_advisory_format_unspecified"
            if modality == "any"
            else "preferred_name_advisory_modality_required"
        ),
        **({"preferred_modality": preferred_modality} if preferred_modality else {}),
    }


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
        provider_protocol=config.provider_protocol,
        chat_max_output_tokens=config.chat_max_output_tokens,
        chat_temperature=config.chat_temperature,
        chat_reasoning_effort=config.chat_reasoning_effort,
        fallback_model=config.fallback_model,
        analysis_model=config.analysis_model,
        fast_model=config.fast_model,
        node_model_routing=config.node_model_routing,
        max_turns=config.max_turns,
        subagent_max_turns=config.subagent_max_turns,
        repair_rounds=config.repair_rounds,
        max_budget_usd=config.max_budget_usd,
        task_budget_tokens=config.task_budget_tokens,
        effort=config.effort,
        thinking_enabled=config.thinking_enabled,
        max_thinking_tokens=config.max_thinking_tokens,
        bare_mode=env_enabled("DF_PROCESSING_SDK_BARE_MODE", "1"),
        isolate_claude_config=env_enabled("DF_PROCESSING_SDK_ISOLATE_CONFIG", "1"),
        short_context_mode=env_enabled("DF_PROCESSING_SDK_SHORT_CONTEXT"),
        stable_python_sandbox=config.stable_python_sandbox,
        candidate_probe_enabled=config.candidate_probe_enabled,
        candidate_probe_max_executions=config.candidate_probe_max_executions,
        candidate_probe_timeout_sec=config.candidate_probe_timeout_sec,
        excel_recalculation_mode=config.excel_recalculation_mode,
        excel_executable=config.excel_executable,
        workspace_copy_limit_mb=config.workspace_copy_limit_mb,
        execution_timeout_sec=config.execution_timeout_sec,
        task_total_timeout_sec=config.task_total_timeout_sec,
        legacy_shadow_diagnostics=config.legacy_shadow_diagnostics,
        max_repeated_semantic_blockers=max(
            0,
            int(os.getenv("DF_PROCESSING_SDK_MAX_REPEATED_SEMANTIC_BLOCKERS", "0")),
        ),
        explicit_subagent_prepass=config.explicit_subagent_prepass,
        best_of_n=max(1, config.best_of_n),
        candidate_temperature_diversity=config.candidate_temperature_diversity,
        dual_candidate_mode=config.dual_candidate_mode,
        dual_candidate_abstain_repair_seed=config.dual_candidate_abstain_repair_seed,
    )


def _recorded_usage_tokens(usage: dict[str, Any]) -> int:
    """Return one non-overlapping total for Claude-style usage dictionaries."""

    explicit_total = usage.get("total_tokens")
    if isinstance(explicit_total, (int, float)) and explicit_total > 0:
        return int(explicit_total)
    return sum(
        max(0, int(usage.get(name) or 0))
        for name in (
            "input_tokens",
            "cache_creation_input_tokens",
            "cache_read_input_tokens",
            "output_tokens",
        )
    )


def _remaining_task_sdk_config(
    base: SDKProcessingConfig,
    *spent_artifacts: SDKProcessingArtifacts,
) -> SDKProcessingConfig:
    """Constrain a new model session by the remaining whole-task budget."""

    spent_cost = sum(float(item.total_cost_usd or 0.0) for item in spent_artifacts)
    spent_tokens = sum(
        _recorded_usage_tokens(item.usage or {}) for item in spent_artifacts
    )
    spent_turns = sum(max(0, int(item.num_turns or 0)) for item in spent_artifacts)
    candidate_probe_used = any(
        int((event.get("candidate_probe_usage") or {}).get("executions") or 0) > 0
        for item in spent_artifacts
        for event in (item.transcript or [])
        if isinstance(event, dict)
    )
    remaining_cost = base.max_budget_usd
    if remaining_cost is not None:
        if spent_tokens > 0 and spent_cost <= 0:
            raise RuntimeError(
                "task budget accounting unavailable after a provider session; "
                "refusing to open another dollar-bounded session"
            )
        remaining_cost = float(remaining_cost) - spent_cost
        if remaining_cost <= 0:
            raise RuntimeError("task budget exhausted before provider session (usd)")
    remaining_tokens = base.task_budget_tokens
    if remaining_tokens is not None:
        remaining_tokens = int(remaining_tokens) - spent_tokens
        if remaining_tokens <= 0:
            raise RuntimeError("task budget exhausted before provider session (tokens)")
    remaining_turns = int(base.max_turns) - spent_turns
    if remaining_turns <= 0:
        raise RuntimeError("task budget exhausted before provider session (turns)")
    return replace(
        base,
        max_budget_usd=remaining_cost,
        task_budget_tokens=remaining_tokens,
        max_turns=remaining_turns,
        candidate_probe_max_executions=(
            0 if candidate_probe_used else base.candidate_probe_max_executions
        ),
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
    output_modality: str | None = None,
) -> PublicTaskEvidence:
    operations = _plan_operations(tabular_ir)
    lowered = str(task_objective or "").lower()
    schema_plan = optimizer_plan.get("schema_plan") if isinstance(optimizer_plan.get("schema_plan"), dict) else {}
    return PublicTaskEvidence(
        modality=output_modality or _infer_run_modality(manifest, task_objective),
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
    evidence_source: AuthoritySource = AuthoritySource.MODEL_GROUNDED_PROPOSAL,
    directly_observed: bool = False,
    binds_explicit_constraint: bool = False,
    safety_impact: bool = False,
) -> EvidenceClaim:
    return EvidenceClaim(
        dimension=dimension,
        status=status,
        confidence=confidence,
        source=source,
        code=code,
        blocking=blocking,
        evidence_source=evidence_source,
        directly_observed=directly_observed,
        binds_explicit_constraint=binds_explicit_constraint,
        safety_impact=safety_impact,
    )


def _attempt_output_fingerprint(attempt: AttemptResult) -> str:
    hashes = sorted(str(value) for value in (attempt.artifact_hashes or {}).values() if str(value))
    if not hashes:
        return ""
    return hashlib.sha256("|".join(hashes).encode("utf-8")).hexdigest()


def _verified_finish_submission_event(attempt: AttemptResult) -> bool:
    """Return whether this attempt has durable model ``run_python.finish`` intent.

    The candidate ledger must not mistake an arbitrary readable file for a
    submitted answer.  A finish event is the narrow exception: it is written
    by the shared candidate owner only after the exact candidate passed the
    same deterministic execution/artifact checks used by ``submit_candidate``.
    """

    event = (attempt.candidate_probe_report or {}).get("submission_event")
    if not isinstance(event, dict):
        return False
    source = str(event.get("source") or "")
    status = str(event.get("status") or "")
    candidate_id = str(event.get("candidate_id") or "")
    validation = attempt.candidate_probe_validation or {}
    return bool(
        source.startswith("run_python.finish")
        and status in {"ready", "consumed"}
        and candidate_id
        and validation.get("execution_verified") is True
        and validation.get("safe_to_submit") is True
    )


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
    artifact_contract_report = next(
        (
            report
            for report in attempt.finalizer_reports or []
            if isinstance(report, dict)
            and report.get("schema_version") == "dataflow.sdk_output_artifact_contract.v1"
        ),
        {},
    )
    output_present = bool(
        artifact_contract_report.get("output_present")
        if "output_present" in artifact_contract_report
        else output_files
    )
    output_within_directory = bool(
        output_dir is None
        or all(output_dir.resolve() in path.resolve().parents for path in output_files)
    )
    expected_workbook = task_evidence.modality == "workbook"
    modality_matches = bool(
        artifact_contract_report.get("modality_matches")
        if "modality_matches" in artifact_contract_report
        else any(
            path.suffix.lower() in {".xlsx", ".xlsm"}
            if expected_workbook
            else path.name == "gt.csv"
            for path in output_files
        )
    )
    output_readable = bool(
        artifact_contract_report.get("output_readable")
        if "output_readable" in artifact_contract_report
        else all(path.is_file() and path.stat().st_size > 0 for path in output_files)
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
            evidence_source=AuthoritySource.MODEL_GROUNDED_PROPOSAL,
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
                    evidence_source=AuthoritySource.HEURISTIC_HYPOTHESIS,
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
                evidence_source=AuthoritySource.ARTIFACT_DIFF,
                directly_observed=True,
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
                evidence_source=AuthoritySource.HEURISTIC_HYPOTHESIS,
            )
        )
    typed_workbook_diff = attempt.workbook_artifact_diff_report or {}
    if typed_workbook_diff.get("applicable"):
        hard_diff_issues = [
            item
            for item in typed_workbook_diff.get("hard_issues") or []
            if isinstance(item, dict)
        ]
        if hard_diff_issues:
            for issue in hard_diff_issues:
                claims.append(
                    _evidence_claim(
                        EvidenceDimension.WORKBOOK_PRESERVATION,
                        EvidenceStatus.FAIL,
                        source="typed_workbook_artifact_diff",
                        code=str(issue.get("code") or "outside_target_workbook_change"),
                        confidence=EvidenceConfidence.HIGH,
                        evidence_source=AuthoritySource.ARTIFACT_DIFF,
                        directly_observed=True,
                        safety_impact=True,
                    )
                )
        else:
            claims.append(
                _evidence_claim(
                    EvidenceDimension.WORKBOOK_PRESERVATION,
                    EvidenceStatus.PASS,
                    source="typed_workbook_artifact_diff",
                    code="outside_target_workbook_preserved",
                    confidence=EvidenceConfidence.HIGH,
                    evidence_source=AuthoritySource.ARTIFACT_DIFF,
                    directly_observed=True,
                )
            )
    for issue in typed_workbook_diff.get("repair_issues") or []:
        if not isinstance(issue, dict):
            continue
        claims.append(
            _evidence_claim(
                EvidenceDimension.WORKBOOK_PRESERVATION,
                EvidenceStatus.FAIL,
                source="typed_workbook_artifact_diff",
                code=str(issue.get("code") or "workbook_diff_needs_repair"),
                evidence_source=AuthoritySource.MODEL_GROUNDED_PROPOSAL,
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
                    evidence_source=AuthoritySource.EXECUTION_FACT,
                    directly_observed=True,
                )
            )
    formula_report = attempt.formula_validation_report or {}
    if formula_report.get("applicable"):
        for issue in formula_report.get("repair_issues") or []:
            if not isinstance(issue, dict):
                continue
            claims.append(
                _evidence_claim(
                    EvidenceDimension.VALUE_SEMANTICS,
                    EvidenceStatus.FAIL,
                    source="formula_validation",
                    code=str(issue.get("code") or "formula_binding_needs_repair"),
                    evidence_source=AuthoritySource.MODEL_GROUNDED_PROPOSAL,
                )
            )
        for issue in formula_report.get("hard_issues") or []:
            if not isinstance(issue, dict):
                continue
            source_value = str(issue.get("evidence_source") or AuthoritySource.ARTIFACT_DIFF.value)
            try:
                authority_source = AuthoritySource(source_value)
            except ValueError:
                authority_source = AuthoritySource.ARTIFACT_DIFF
            claims.append(
                _evidence_claim(
                    EvidenceDimension.VALUE_SEMANTICS,
                    EvidenceStatus.FAIL,
                    source="formula_validation",
                    code=str(issue.get("code") or "formula_validation_failed"),
                    confidence=EvidenceConfidence.HIGH,
                    evidence_source=authority_source,
                    directly_observed=bool(issue.get("directly_observed", True)),
                    binds_explicit_constraint=bool(issue.get("binds_explicit_constraint", True)),
                    safety_impact=bool(issue.get("safety_impact", False)),
                )
            )
        if formula_report.get("verified_formula_cells"):
            claims.append(
                _evidence_claim(
                    EvidenceDimension.VALUE_SEMANTICS,
                    EvidenceStatus.PASS,
                    source="formula_validation",
                    code="formula_targets_present",
                    confidence=EvidenceConfidence.HIGH,
                    evidence_source=AuthoritySource.ARTIFACT_DIFF,
                    directly_observed=True,
                )
            )
    return PublicCandidate(
        candidate_id=candidate_id,
        origin=origin,
        execution=PublicExecutionEvidence(
            execution_ok=bool(
                execution_result.get("returncode") == 0
                and (
                    attempt.accepted_for_runtime
                    or _verified_finish_submission_event(attempt)
                )
            ),
            output_present=output_present,
            output_readable=output_readable,
            output_within_directory=output_within_directory,
            input_unchanged=attempt.input_unchanged,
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


def _secret_free_run_config(config: ProcessingClaudeSDKConfig) -> dict[str, Any]:
    payload = asdict(config)
    payload.pop("api_key", None)
    return payload


def _runtime_source_manifest() -> list[dict[str, str]]:
    sources = {
        Path(__file__).resolve(),
        Path(run_processing_orchestrator.__code__.co_filename).resolve(),
        Path(run_solution_script.__code__.co_filename).resolve(),
    }
    return [
        {
            "path": str(path),
            "sha256": _sha256_file(path),
        }
        for path in sorted(sources, key=lambda item: str(item).casefold())
        if path.is_file()
    ]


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


def _semantic_blocker_signature(attempt: AttemptResult) -> tuple[str, ...]:
    """Return a stable public-evidence signature for unresolved semantics.

    Codes alone are too coarse: a repair can legitimately retain the same
    check while reducing the affected cells. Include the public location or a
    compact evidence value so only an unchanged blocker set triggers the
    repeated-repair stop.
    """

    tokens: set[str] = set()
    reports = (
        attempt.formula_validation_report,
        attempt.workbook_artifact_diff_report,
        attempt.plan_conformance_report,
    )
    for report in reports:
        if not isinstance(report, dict):
            continue
        for field_name in (
            "blocking_issues",
            "advisory_public_failures",
            "hard_issues",
            "repair_issues",
        ):
            for issue in report.get(field_name) or []:
                if not isinstance(issue, dict):
                    continue
                if issue.get("runtime_disposition") not in {"repair", "hard_block"}:
                    continue
                code = str(issue.get("code") or "").strip()
                if not code:
                    continue
                location = str(issue.get("cell") or "").strip()
                if not location:
                    evidence = issue.get("evidence")
                    if isinstance(evidence, list):
                        location = json.dumps(evidence[:8], ensure_ascii=False, sort_keys=True, default=str)
                    elif evidence not in (None, ""):
                        location = json.dumps(evidence, ensure_ascii=False, sort_keys=True, default=str)
                repair_scope = str(issue.get("repair_scope") or "").strip()
                tokens.add("|".join((code, location, repair_scope)))
    for issue in attempt.operation_graph_validation.get("issues") or []:
        if not isinstance(issue, dict):
            continue
        code = str(issue.get("code") or "operation_graph_issue").strip()
        location = str(issue.get("node_id") or issue.get("target_id") or "").strip()
        tokens.add("|".join((code, location, "operation_graph")))
    return tuple(sorted(tokens))


def _public_feedback_from_reports(
    *,
    hygiene_report: dict[str, Any],
    finalizer_reports: list[dict[str, Any]],
) -> dict[str, Any]:
    failure_codes: list[dict[str, Any]] = []
    for issue in hygiene_report.get("issues") or []:
        if not isinstance(issue, dict):
            continue
        # Successfully applied deterministic hygiene patches are audit evidence,
        # not unresolved semantic failures. Feeding them back to the model causes
        # an unnecessary whole-script regeneration after the executable script
        # has already been repaired and revalidated.
        if issue.get("patch_applied") is True:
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
        if issue.get("runtime_disposition") not in {"repair", "hard_block"}:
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
            if issue.get("runtime_disposition") not in {"repair", "hard_block"}:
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


def _formula_failure_feedback(formula_validation_report: dict[str, Any]) -> dict[str, Any]:
    failure_codes: list[dict[str, Any]] = []
    for field_name in ("hard_issues", "repair_issues"):
        for issue in formula_validation_report.get(field_name) or []:
            if not isinstance(issue, dict) or not str(issue.get("code") or "").strip():
                continue
            failure_codes.append(
                {
                    "code": str(issue["code"]),
                    "message": str(issue.get("message") or ""),
                    "source": "formula_validation",
                    "repair_scope": "formula_cells_and_binding",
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


def _legacy_repair_context_from_attempt(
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
        "formula_validation_report": attempt.formula_validation_report,
        "reflection_report": attempt.reflection_report,
        "tabular_optimizer_plan_conformance": attempt.plan_conformance_report,
        "operation_graph_validation": attempt.operation_graph_validation,
    }
    public_failure_feedback = _public_feedback_from_reports(
        hygiene_report=attempt.hygiene_report,
        finalizer_reports=attempt.finalizer_reports,
    )
    semantic_failure_feedback = _semantic_failure_feedback(attempt.semantic_risk_report)
    workbook_failure_feedback = _workbook_failure_feedback(attempt.workbook_evidence_report)
    formula_failure_feedback = _formula_failure_feedback(attempt.formula_validation_report)
    public_failure_feedback["failure_codes"] = _dedupe_failure_code_dicts(
        [
            *(public_failure_feedback.get("failure_codes") or []),
            *(semantic_failure_feedback.get("failure_codes") or []),
            *(workbook_failure_feedback.get("failure_codes") or []),
            *(formula_failure_feedback.get("failure_codes") or []),
            *(
                {
                    "code": str(item.get("code") or "plan_conformance_repair"),
                    "message": str(item.get("message") or ""),
                    "source": "plan_conformance",
                    "repair_scope": str(item.get("repair_scope") or "code_lowering"),
                    "issue": item,
                }
                for item in (attempt.plan_conformance_report.get("repair_issues") or [])
                if isinstance(item, dict)
            ),
            *(
                {
                    "code": str(item.get("code") or "operation_graph_repair"),
                    "message": str(item.get("message") or ""),
                    "source": "operation_graph_validation",
                    "repair_scope": "operation_graph",
                    "issue": item,
                }
                for item in (attempt.operation_graph_validation.get("issues") or [])
                if isinstance(item, dict)
            ),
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


def _legacy_repair_context_public_preview(repair_context: dict[str, Any]) -> dict[str, Any]:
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


def _repair_context_from_attempt(
    attempt: AttemptResult,
    *,
    task_objective: str,
    workspace_manifest: list[dict[str, Any]],
    workbook_task_contract: dict[str, Any],
    data_profiling: dict[str, Any],
) -> dict[str, Any]:
    """Default repair path: evidence facts only, never legacy semantic guesses."""

    return build_evidence_repair_context(
        attempt,
        task_objective=task_objective,
        workspace_manifest=workspace_manifest,
        workbook_task_contract=workbook_task_contract,
        data_profiling=data_profiling,
        previous_code=_read_text_safely(attempt.script_path),
        locate_failure=locate_failure_block,
    )


def _repair_context_public_preview(repair_context: dict[str, Any]) -> dict[str, Any]:
    return build_evidence_repair_preview(repair_context)


async def _run_processing_orchestrator_with_task_timeout(**kwargs: Any) -> tuple[SDKProcessingPayload, SDKProcessingArtifacts]:
    task_deadline = kwargs.get("task_deadline_monotonic")
    remaining = (
        max(0.0, float(task_deadline) - time.monotonic())
        if task_deadline is not None
        else 0.0
    )
    configured = max(0.0, float(os.getenv("DF_PROCESSING_SDK_PROVIDER_TASK_TIMEOUT_SEC", "0") or 0))
    timeout_sec = (
        min(configured, remaining) if configured else remaining
    ) if task_deadline is not None else configured
    if task_deadline is not None and timeout_sec <= 0:
        raise ProcessingRuntimePause(
            {
                "decision": "pause_diagnosis",
                "schema_version": "tableflow.processing.execution-event.v2",
                "stage": "task",
                "code": "task_total_timeout",
                "state": "interrupted",
                "origin": "none",  # Budget exhaustion is not proof of an actor fault.
                "model_actionable": False,
                "termination_kind": "resource_limit",
                "cause_evidence": {
                    "task_wall_clock_limit_seconds": 0,
                    "completion_observed": False,
                },
                "effects": {"request": "unknown", "session": "unknown", "script": "unknown"},
                "recovery_action": "wait_operator",
            }
        )
    if timeout_sec <= 0:
        return await run_processing_orchestrator(**kwargs)
    try:
        return await asyncio.wait_for(run_processing_orchestrator(**kwargs), timeout=timeout_sec)
    except asyncio.TimeoutError as exc:
        raise ProcessingRuntimePause(
            {
                "decision": "pause_diagnosis",
                "schema_version": "tableflow.processing.execution-event.v2",
                "stage": "task",
                "code": "task_total_timeout",
                "state": "interrupted",
                "origin": "none",
                "model_actionable": False,
                "termination_kind": "resource_limit",
                "cause_evidence": {
                    "task_wall_clock_limit_seconds": timeout_sec,
                    "completion_observed": False,
                },
                "effects": {
                    "request": "unknown",
                    "session": "unknown",
                    "script": "unknown",
                },
                "recovery_action": "wait_operator",
            }
        ) from exc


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
    # Host admission is independent of generated-code permissions. Fail before
    # spending provider calls, not after a valid script has been generated.
    if any(Path(path).suffix.casefold() in {".xlsx", ".xlsm"} for path in task.input_paths):
        from .excel_recalculation import preflight_excel_host
        preflight_excel_host(getattr(config, "excel_executable", ""))
    total_timeout_sec = max(0, int(getattr(config, "task_total_timeout_sec", 0) or 0))
    task_deadline_monotonic = time.monotonic() + total_timeout_sec if total_timeout_sec > 0 else None
    inherited_deadline = os.getenv("DF_PROCESSING_SDK_TASK_DEADLINE_MONOTONIC", "").strip()
    if inherited_deadline:
        import math
        owner_deadline = float(inherited_deadline)
        if not math.isfinite(owner_deadline):
            raise ValueError("Task owner deadline must be finite")
        task_deadline_monotonic = min(task_deadline_monotonic, owner_deadline) if task_deadline_monotonic is not None else owner_deadline
        if task_deadline_monotonic <= time.monotonic():
            raise TimeoutError("Task owner deadline exhausted before SDK preparation")
    _public_finalizer_mode(config)
    preparation_started = time.perf_counter()
    run_dir = Path(task.output_dir).resolve()
    _assert_private_run_path_budget(run_dir)
    workspace_dir = run_dir / _PRIVATE_WORKSPACE_DIR
    attempts_dir = run_dir / _PRIVATE_ATTEMPTS_DIR
    sheet_role_report_path = run_dir / "sheet_role_isolation_report.json"
    manifest = _copy_inputs(
        [Path(path) for path in task.input_paths],
        workspace_dir,
        task_objective=task.task_objective,
        isolation_report_path=sheet_role_report_path,
        isolate_sheet_roles=config.sheet_role_isolation,
        copy_limit_mb=config.workspace_copy_limit_mb,
    )
    profile = _select_runtime_public_profile(
        manifest,
        task_objective=task.task_objective,
        provided_profile=task.data_profiling,
    )
    input_formula_graphs, input_formula_graph_report = _build_input_formula_graphs(manifest)
    input_formula_graph_path = run_dir / "input_formula_graphs.json"
    _write_json(input_formula_graph_path, input_formula_graph_report)
    if input_formula_graphs:
        profile = dict(profile)
        profile["workbook_formula_evidence"] = _compact_input_formula_graphs(input_formula_graphs)
    preparation_ms = int((time.perf_counter() - preparation_started) * 1000)
    planning_started = time.perf_counter()
    # The deterministic workbook semantic compiler is retained only for offline
    # migration experiments.  It guessed task intent, write sets, and formulas;
    # placing those guesses in the prompt or using them to rewrite a candidate
    # gave a weaker parser more semantic authority than the primary model.
    # Production now relies on objective workbook facts, model-owned bindings,
    # and post-execution facts only.
    semantic_contracts: list[WorkbookSemanticContract] = []
    semantic_compilation_report: dict[str, Any] = {
        "schema_version": "dataflow.sdk_workbook_semantic_compilation.v1",
        "enabled": False,
        "status": "retired_from_production_hot_path",
        "contracts": [],
        "errors": [],
        "policy": (
            "heuristic task interpretation cannot enter the model prompt, mutate "
            "an artifact, or influence candidate acceptance"
        ),
    }
    semantic_contract_path = run_dir / "workbook_semantic_contract.json"
    _write_json(semantic_contract_path, semantic_compilation_report)
    model_grounded_workbook_intent_required = False
    default_output_name = getattr(task, "default_output_name", "gt.csv") or "gt.csv"
    (
        output_modality,
        output_required_names,
        output_minimum_count,
    ) = _resolve_output_artifact_contract(task, manifest)
    declared_output_contract = getattr(task, "output_artifact_contract", None)
    declared_kind = getattr(declared_output_contract, "kind", "auto")
    declared_kind = str(getattr(declared_kind, "value", declared_kind)).casefold()
    public_output_artifact_contract = _public_output_artifact_contract(
        modality=output_modality,
        required_names=output_required_names,
        minimum_count=output_minimum_count,
        default_output_name=default_output_name,
        authority="runtime_default" if declared_kind == "auto" and not output_required_names and output_minimum_count == 1 else "caller",
        preferred_modality=_infer_run_modality(manifest, task.task_objective) if output_modality == "any" else None,
    )
    output_path_budget = _assert_private_run_path_budget(
        run_dir,
        output_names=tuple(output_required_names) or (default_output_name,),
    )
    public_run_config = _secret_free_run_config(config)
    config_fingerprint = hashlib.sha256(
        json.dumps(
            public_run_config,
            sort_keys=True,
            ensure_ascii=False,
            default=str,
        ).encode("utf-8")
    ).hexdigest()
    run_manifest = {
        "schema_version": "dataflow.processing.run_manifest.v1",
        "task_id": str(task.task_id),
        "task_objective_sha256": hashlib.sha256(
            str(task.task_objective or "").encode("utf-8")
        ).hexdigest(),
        "status": "running",
        "workspace_manifest": manifest,
        "output_artifact_contract": public_output_artifact_contract,
        "config": public_run_config,
        "config_sha256": config_fingerprint,
        "runtime_sources": _runtime_source_manifest(),
        "private_layout": _private_layout_manifest(),
        "path_budget": output_path_budget,
        "provider_request_events": {
            "path": "request_events.json",
            "schema_version": "dataflow.processing.provider_request_events.v1",
            "recovery_budget": _provider_runtime_error_extra_attempt_budget(),
            "status": "none",
        },
    }
    _write_json(run_dir / "workspace_manifest.json", manifest)
    request_events: list[dict[str, Any]] = []
    request_events_path = run_dir / "request_events.json"
    _write_json(
        request_events_path,
        {
            "schema_version": "dataflow.processing.provider_request_events.v1",
            "task_id": str(task.task_id),
            "events": request_events,
            "status": "none",
            "recovery_budget": _provider_runtime_error_extra_attempt_budget(),
        },
    )
    _write_json(run_dir / "run_manifest.json", run_manifest)
    if config.legacy_shadow_diagnostics:
        try:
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
        except Exception as exc:
            tabular_ir = {
                **_failed_legacy_report("tabular_ir", exc),
                "nodes": [],
            }
            optimizer_plan = {
                **_failed_legacy_report("tabular_optimizer", exc),
                "logical_plan": [],
                "schema_plan": {},
            }
    else:
        tabular_ir = {
            **_disabled_legacy_report("tabular_ir"),
            "nodes": [],
        }
        optimizer_plan = {
            **_disabled_legacy_report("tabular_optimizer"),
            "logical_plan": [],
            "schema_plan": {},
        }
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
    if config.legacy_shadow_diagnostics:
        try:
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
        except Exception as exc:
            diagnostic_error = _failed_legacy_report("runtime_memory", exc)
            memory_snapshot = diagnostic_error
            experience_replay_summary = diagnostic_error
            memory_attribution = diagnostic_error
    else:
        memory_snapshot = _disabled_legacy_report("runtime_memory_snapshot")
        experience_replay_summary = _disabled_legacy_report("experience_replay")
        memory_attribution = _disabled_legacy_report("runtime_memory_attribution")
    memory_ms = int((time.perf_counter() - memory_started) * 1000)
    sdk_cfg = _sdk_config(config)
    sdk_env = config.sdk_env()
    attempts: list[AttemptResult] = []
    combined_artifacts = SDKProcessingArtifacts()
    task_outcome: dict[str, Any] = {}
    # The candidate session owns the durable submission-event file. Keep a
    # reference to that owner across the outer publication loop so the event
    # is acknowledged only after the exact candidate has actually published.
    submission_probe_session = None
    submission_event_ack: dict[str, Any] = {}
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
    if (
        not config.script_replay_enabled
        and not config.script_replay_only
        and not model_grounded_workbook_intent_required
    ):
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
        output_modality=(None if output_modality == "any" else output_modality),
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
    provider_recovery_exhausted = False
    provider_recovery_ordinal = 0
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
    previous_semantic_blocker_signature: tuple[str, ...] = ()
    repeated_semantic_blocker_count = 0
    semantic_early_stop: dict[str, Any] = {}
    attempt_index = 0
    attempt_loop_started = time.perf_counter()
    while attempt_index < effective_max_attempts:
        completion_origin = "none"
        dual_initial_origin = ""
        if dual_candidate_enabled and attempt_index == 0:
            dual_initial_origin = CandidateOrigin.INCREMENTAL.value
        elif dual_candidate_enabled and attempt_index == 1:
            dual_initial_origin = CandidateOrigin.MONOLITHIC.value
        use_replay = replay_match is not None and not replay_consumed
        replay_kind = ""
        if use_replay:
            completion_origin = "script_replay"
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
            completion_origin = "script_replay_no_match"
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
            completion_origin = "incremental_runtime"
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
            provider_call_started = time.perf_counter()
            provider_call_started_wall_ms = int(time.time() * 1000)
            try:
                # Phase E: Best-of-N candidate generation (default N=1, off)
                bon = max(1, sdk_cfg.best_of_n)
                if bon > 1 and not repair_context and not dual_initial_origin:
                    completion_origin = "best_of_n_runtime_selection"
                    # Only use Best-of-N for initial attempt, not repair
                    candidates_raw: list[tuple[SDKProcessingPayload, str, dict[str, Any]]] = []
                    bon_combined_artifacts = SDKProcessingArtifacts()
                    for ci in range(bon):
                        div_params = candidate_diversity_params(ci, bon)
                        bon_payload, candidate_artifacts = await _run_processing_orchestrator_with_task_timeout(
                            workspace_root=workspace_dir,
                            cfg=_remaining_task_sdk_config(
                                sdk_cfg,
                                combined_artifacts,
                                bon_combined_artifacts,
                            ),
                            env=sdk_env,
                            settings=None,
                            setting_sources=None,
                            task_objective=task.task_objective,
                            score_rule=task.score_rule,
                            workspace_manifest=manifest,
                            workbook_task_contract=task.workbook_task_contract,
                            data_profiling=profile,
                            output_artifact_contract=public_output_artifact_contract,
                            tabular_ir=tabular_ir,
                            optimizer_plan=optimizer_plan,
                            repair_context=None,
                            task_deadline_monotonic=task_deadline_monotonic,
                            **({k: v for k, v in div_params.items() if k in ("effort",)}),
                        )
                        script_text = bon_payload.final_script or ""
                        candidates_raw.append((bon_payload, script_text, {"effort": div_params.get("effort", "medium")}))
                        bon_combined_artifacts.merge(candidate_artifacts)
                    sdk_artifacts = bon_combined_artifacts
                    # Select best candidate
                    features = detect_task_features(task.task_objective, task.input_paths)
                    best_idx, payload, _ = select_best_candidate(candidates_raw, features)
                    logger.info("best_of_%d selected candidate %d (of %d)", bon, best_idx + 1, bon)
                else:
                    payload, sdk_artifacts = await _run_processing_orchestrator_with_task_timeout(
                        workspace_root=workspace_dir,
                        cfg=_remaining_task_sdk_config(
                            sdk_cfg,
                            combined_artifacts,
                        ),
                        env=sdk_env,
                        settings=None,
                        setting_sources=None,
                        task_objective=task.task_objective,
                        score_rule=task.score_rule,
                        workspace_manifest=manifest,
                        workbook_task_contract=task.workbook_task_contract,
                        data_profiling=profile,
                        output_artifact_contract=public_output_artifact_contract,
                        tabular_ir=tabular_ir,
                        optimizer_plan=optimizer_plan,
                        repair_context=None if dual_initial_origin == CandidateOrigin.MONOLITHIC.value else repair_context,
                        task_deadline_monotonic=task_deadline_monotonic,
                    )
                    completion_origin = "primary_model"
            except Exception as exc:
                provider_text = f"{type(exc).__name__}: {exc}"
                is_transient = _is_transient_provider_exception(exc)
                is_permanent = _permanent_provider_error_text(provider_text)
                if not (is_transient or is_permanent):
                    # Unexpected SDK/runtime bugs must remain visible to the
                    # caller; they are not transport recovery events.
                    raise
                completion_origin = "provider_request_recovery"
                provider_recovery_ordinal += 1
                consecutive_provider_timeouts += 1
                # This boundary cannot certify partial tool effects or recover
                # consumed turns/usage. Reopening a session could replay edits
                # and reset budgets. Lower-level supported request retries are
                # unchanged; an escaped interruption requires reconciliation.
                can_retry = False
                action = "retry_scheduled" if can_retry else "terminated"
                request_events.append(
                    _provider_request_event(
                        task_id=task.task_id,
                        ordinal=provider_recovery_ordinal,
                        elapsed_ms=int((time.perf_counter() - provider_call_started) * 1000),
                        started_at_unix_ms=provider_call_started_wall_ms,
                        ended_at_unix_ms=int(time.time() * 1000),
                        error=exc,
                        action=action,
                        recovery_used=provider_runtime_error_extras_used,
                        recovery_budget=provider_runtime_error_extra_budget,
                        consecutive_failures=consecutive_provider_timeouts,
                    )
                )
                request_events[-1]["recovery_blocked_reason"] = (
                    "partial_execution_and_usage_require_reconciliation"
                    if is_transient else "permanent_provider_failure"
                )
                _write_json(
                    request_events_path,
                    {
                        "schema_version": "dataflow.processing.provider_request_events.v1",
                        "task_id": str(task.task_id),
                        "events": request_events,
                        "status": action,
                        "recovery_budget": provider_runtime_error_extra_budget,
                    },
                )
                if can_retry:
                    # This is a request recovery, not an SDK solution attempt:
                    # no a/N/s.py directory, candidate, guard, or attempt
                    # budget is created for the failed transport call.
                    provider_runtime_error_extras_used += 1
                    continue
                provider_recovery_exhausted = True
                break
            consecutive_provider_timeouts = 0
        combined_artifacts.merge(sdk_artifacts)
        if payload.completion_status != "completed":
            task_outcome = {
                "status": payload.completion_status,
                "summary": payload.summary,
                "questions": list(payload.questions),
                "limitations": list(payload.limitations),
            }
            # No generated program, publication, or implicit candidate choice.
            semantic_early_stop = {
                "schema_version": "dataflow.sdk_run_termination.v1",
                "reason": payload.completion_status,
                "origin": "model",
                "requires_user_input": payload.completion_status == "needs_clarification",
                "attempt_count": len(attempts),
            }
            break
        probe_owner = getattr(sdk_artifacts, "_candidate_probe_session", None)
        if probe_owner is not None:
            submission_probe_session = probe_owner
        # The orchestrator may return a private, fully validated candidate
        # publication ticket.  It is intentionally separate from
        # ``payload.final_script``: the latter always means "execute this new
        # script" whereas the ticket means "publish these exact bytes that
        # already ran in the inner candidate session".
        candidate_submission = dict(sdk_artifacts.candidate_submission or {})
        completion_action = sdk_artifacts.completion_action
        candidate_requested = bool(str(payload.selected_candidate_id or "").strip())
        invalid_completion = bool(
            completion_action is not None
            and completion_action.kind == "invalid"
        )
        candidate_reuse = bool(
            not invalid_completion
            and candidate_submission.get("valid")
            and str(candidate_submission.get("candidate_id") or "")
            == str(payload.selected_candidate_id or "")
        )
        if dual_initial_origin:
            candidate_dir_name = (
                "i"
                if dual_initial_origin == CandidateOrigin.INCREMENTAL.value
                else "m"
            )
            attempt_dir = run_dir / _PRIVATE_CANDIDATES_DIR / candidate_dir_name
        else:
            attempt_dir = attempts_dir / str(attempt_index + 1)
        output_dir = attempt_dir / _PRIVATE_ATTEMPT_OUTPUT_DIR
        script_path = attempt_dir / _PRIVATE_SCRIPT_NAME
        attempt_dir.mkdir(parents=True, exist_ok=True)
        if output_dir.exists():
            resolved_output = output_dir.resolve()
            resolved_attempt = attempt_dir.resolve()
            if resolved_attempt not in resolved_output.parents:
                raise RuntimeError(f"Refusing to clear output outside attempt dir: {resolved_output}")
            shutil.rmtree(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        if candidate_reuse:
            source_script = Path(str(candidate_submission.get("script_path") or "")).resolve()
            try:
                source_root = Path(str(candidate_submission.get("output_dir") or "")).resolve().parent
                if source_script.is_symlink() or source_root not in source_script.parents:
                    raise ValueError("candidate script path escaped its private session")
                script_bytes = source_script.read_bytes()
                expected_script = str(candidate_submission.get("script_sha256") or "")
                if expected_script and hashlib.sha256(script_bytes).hexdigest() != expected_script:
                    raise ValueError("candidate script identity changed before publication")
                script_path.write_bytes(script_bytes)
            except Exception as exc:
                candidate_reuse = False
                candidate_submission["valid"] = False
                candidate_submission["reason"] = f"candidate_script_publish_validation_failed:{type(exc).__name__}"
                candidate_failure = {
                    "candidate_id": str(
                        candidate_submission.get("candidate_id")
                        or payload.selected_candidate_id
                        or ""
                    ),
                    "stage": "publication",
                    "type": "candidate_script_publish_validation_failed",
                    "message": (
                        "candidate bytes failed publication identity validation; "
                        "the candidate was not published and was not re-executed"
                    ),
                    "affected_cells": [],
                    "submission_status": "not_published",
                    "allowed_actions": [
                        "select_other_observed_candidate",
                        "submit_new_complete_script",
                    ],
                }
                validation = dict(payload.candidate_probe_validation or {})
                validation.update(
                    {
                        "execution_verified": False,
                        "safe_to_submit": False,
                        "reason": candidate_submission["reason"],
                        "submission_failure": candidate_failure,
                    }
                )
                payload.candidate_probe_validation = validation
                # Do not fall back to ``payload.final_script`` after a
                # selected-candidate publication failure.  That would turn a
                # failed publication into an unrequested second execution.
                invalid_completion = True
                sdk_artifacts.completion_action = SDKCompletionAction(
                    kind="invalid",
                    selection_origin="model",
                    candidate_id=str(candidate_submission.get("candidate_id") or payload.selected_candidate_id or ""),
                    reason=str(candidate_submission["reason"]),
                )
        elif invalid_completion:
            # Do not guess precedence when the model supplied both completion
            # forms, or selected an unpublishable candidate.  The existing
            # deterministic completion-action guard records the conflict
            # without synthesizing an empty script, executing code, or
            # silently selecting a different artifact.
            pass
        else:
            script_path.write_text(payload.final_script or "", encoding="utf-8")
        hygiene_path = attempt_dir / _PRIVATE_HYGIENE_SCRIPT_NAME
        if config.legacy_shadow_diagnostics and not invalid_completion:
            try:
                raw_pre_final_lesson_guard = review_pre_final_lesson_guard(
                    script_path=script_path,
                    task_objective=task.task_objective,
                    raw_paths=[item["workspace_path"] for item in manifest],
                    experience_replay_summary=experience_replay_summary,
                )
            except Exception as exc:
                raw_pre_final_lesson_guard = _failed_legacy_report(
                    "pre_final_lesson_guard", exc
                )
            try:
                hygiene_report_dict = _shadow_hygiene_report(
                    review_generated_script(
                        script_path,
                        raw_paths=[item["workspace_path"] for item in manifest],
                        task_objective=task.task_objective,
                        patched_script_path=hygiene_path,
                    ).to_dict()
                )
            except Exception as exc:
                hygiene_report_dict = _failed_legacy_report("script_hygiene", exc)
        else:
            raw_pre_final_lesson_guard = _disabled_legacy_report(
                "pre_final_lesson_guard"
            )
            hygiene_report_dict = _disabled_legacy_report("script_hygiene")
        # The old hygiene layer contains heuristic semantic rewrites. Preserve
        # its report for audit, but execute the model's candidate unchanged;
        # syntax/safety failures are handled by authoritative guards and a
        # bounded model repair.
        execution_script = script_path
        if config.legacy_shadow_diagnostics and not invalid_completion:
            try:
                plan_conformance_report = review_plan_conformance(
                    script_path=execution_script,
                    operation_plan=payload.operation_plan,
                    tabular_ir=tabular_ir,
                    optimizer_plan=optimizer_plan,
                    operation_plan_source=payload.operation_plan_source,
                )
            except Exception as exc:
                plan_conformance_report = _failed_legacy_report(
                    "plan_conformance", exc
                )
        else:
            plan_conformance_report = _disabled_legacy_report("plan_conformance")
        if invalid_completion:
            pre_execution_guard = _candidate_submission_guard_report(
                candidate_id=str(payload.selected_candidate_id or ""),
                failure=(payload.candidate_probe_validation or {}).get(
                    "submission_failure"
                ),
            )
        else:
            pre_execution_guard = _merge_pre_execution_guards(
                script_structure_guard=_pre_execution_script_guard(
                    execution_script,
                    task_objective=task.task_objective,
                    tabular_ir=tabular_ir,
                    workbook_task_contract=task.workbook_task_contract,
                    authorized_write_targets=[
                        target.model_dump(mode="json")
                        for target in _operation_graph_targets(payload)
                        if target.authorizes_write_scope
                    ],
                ),
                pre_final_lesson_guard=raw_pre_final_lesson_guard,
                plan_conformance_guard=plan_conformance_report,
            )
        # A direct final script does not use candidate slots, but it still
        # starts the same physical Python/Excel lifecycle.  When the
        # orchestrator did not create a candidate session (for example replay
        # or candidate probes disabled), create a gate-only session on the
        # deterministic task root so a later repair observes the same durable
        # cleanup proof.  It never executes a candidate and never consumes a
        # model allowance.
        physical_gate_session = getattr(
            sdk_artifacts, "_candidate_probe_session", None
        )
        if not candidate_reuse and physical_gate_session is None:
            remaining_for_gate = (
                max(1, int(task_deadline_monotonic - time.monotonic()))
                if task_deadline_monotonic is not None
                else max(1, int(config.execution_timeout_sec))
            )
            physical_gate_session = CandidateProbeSession(
                workspace_root=workspace_dir.resolve(),
                probe_root=_candidate_probe_root(workspace_dir.resolve()),
                max_executions=0,
                timeout_sec=min(max(1, int(config.execution_timeout_sec)), remaining_for_gate),
                total_timeout_sec=min(max(1, int(config.execution_timeout_sec)), remaining_for_gate),
                task_deadline_monotonic=task_deadline_monotonic,
                public_task=str(task.task_objective or ""),
                excel_recalculation_mode=str(
                    getattr(config, "excel_recalculation_mode", "off") or "off"
                ),
                excel_executable=str(
                    getattr(config, "excel_executable", "") or ""
                ),
            )
            setattr(sdk_artifacts, "_candidate_probe_session", physical_gate_session)
        execution_gate = dict(
            getattr(physical_gate_session, "execution_gate", None)
            or getattr(sdk_artifacts, "execution_gate", {})
            or {}
        )
        if execution_gate:
            sdk_artifacts.execution_gate = dict(execution_gate)
        # Publishing a previously executed, identity-verified candidate does
        # not start Excel and therefore does not need physical admission.  A
        # new direct final script does: preserve the gate instead of letting a
        # cleanup-uncertain attempt silently launch another worker.
        if execution_gate.get("status") == "blocked" and not candidate_reuse:
            pre_execution_guard = _execution_gate_guard_report(
                pre_execution_guard,
                execution_gate,
            )
        if pre_execution_guard["valid"] and not invalid_completion:
            if candidate_reuse:
                execution = _publish_selected_candidate(
                    candidate_submission,
                    attempt_dir=attempt_dir,
                    output_dir=output_dir,
                )
            else:
                remaining_for_execution = (
                    max(0.0, task_deadline_monotonic - time.monotonic())
                    if task_deadline_monotonic is not None
                    else float(config.execution_timeout_sec)
                )
                if remaining_for_execution <= 0:
                    raise ProcessingRuntimePause({
                        "decision": "pause_diagnosis",
                        "schema_version": "tableflow.processing.execution-event.v2",
                        "stage": "task",
                        "code": "task_total_timeout",
                        "state": "interrupted",
                        "origin": "none",  # Resource limit, not a model/infra diagnosis.
                        "model_actionable": False,
                        "termination_kind": "resource_limit",
                        "cause_evidence": {
                            "task_wall_clock_limit_seconds": total_timeout_sec,
                            "completion_observed": False,
                        },
                        "effects": {"request": "unknown", "session": "unknown", "script": "not_started"},
                        "recovery_action": "wait_operator",
                    })
                execution = run_solution_script(
                    script_path=execution_script,
                    input_dir=workspace_dir,
                    output_dir=output_dir,
                    timeout_sec=min(config.execution_timeout_sec, remaining_for_execution),
                    # The script runner has its own activity and total limits;
                    # pass the shared task remainder to both so a fresh local
                    # process cannot silently receive another full lifetime.
                    total_timeout_sec=max(1, int(remaining_for_execution)),
                    sandbox_enabled=sdk_cfg.stable_python_sandbox,
                )
        else:
            execution = _blocked_execution_result(
                script_path=execution_script,
                input_dir=workspace_dir,
                output_dir=output_dir,
                guard_report=pre_execution_guard,
            )
        if execution.execution_event:
            event = normalize_execution_event(execution.execution_event)
            gate_record = None
            if not candidate_reuse and physical_gate_session is not None:
                gate_record = physical_gate_session.record_physical_execution_event(
                    event,
                    action="direct_final_script",
                    candidate_id="final_script",
                    source="outer_runner",
                    execution_evidence=getattr(execution, "execution_evidence", {}),
                )
                sdk_artifacts.execution_gate = dict(
                    physical_gate_session.execution_gate
                )
                sdk_artifacts.candidate_probe_report = physical_gate_session.report()
            decision = str(
                (gate_record or {}).get("dispatch_decision")
                or dispatch_execution_event(event)
            )
            if decision not in {"complete", "feedback_to_model"}:
                # The direct final_script path has the same causal boundary
                # as inner candidates. Persist before leaving; never turn a
                # service/observation/publication interruption into code repair.
                evidence_path = attempt_dir / "execution_interruption.json"
                _write_json(evidence_path, execution.to_dict())
                _write_json(run_dir / "transcript.json", {
                    "transcript": combined_artifacts.transcript,
                    "tool_calls": combined_artifacts.tool_calls,
                    "usage": combined_artifacts.usage,
                })
                raise ProcessingRuntimePause({
                    "decision": decision, "execution_event": event,
                    "execution_result_path": str(evidence_path),
                    "sdk_usage": dict(combined_artifacts.usage),
                })
        processed_files = execution.output_files
        run_modality = output_modality
        output_artifact_contract_report = _output_artifact_contract_report(
            execution=execution,
            output_dir=output_dir,
            modality=run_modality,
            expected_csv_name=default_output_name,
            required_names=output_required_names,
            minimum_count=output_minimum_count,
        )
        submission_failure = (
            (payload.candidate_probe_validation or {}).get("submission_failure")
            if candidate_requested
            else None
        )
        publication_failure = (
            str(
                submission_failure.get("message")
                or (payload.candidate_probe_validation or {}).get("reason")
                or "candidate publication failed"
            )[:800]
            if isinstance(submission_failure, dict)
            else execution.stderr[-800:]
            if candidate_requested and not execution.ok
            else ""
        )
        candidate_publication = {
            "schema_version": "dataflow.processing.candidate_publication.v1",
            "status": (
                "published"
                if candidate_reuse and execution.ok
                else "failed"
                if candidate_requested
                else "not_requested"
            ),
            "candidate_id": str(
                candidate_submission.get("candidate_id")
                or payload.selected_candidate_id
                or ""
            )
            if candidate_requested
            else "",
            "execution_origin": (
                "candidate_reuse"
                if candidate_reuse
                else "candidate_selection_rejected"
                if candidate_requested
                else "new_script"
            ),
            "reexecuted": False if candidate_reuse else None,
            "failure": publication_failure,
            **(
                {"failure_details": submission_failure}
                if isinstance(submission_failure, dict)
                else {}
            ),
        }
        runtime_completion_action = sdk_artifacts.completion_action
        if runtime_completion_action is None:
            runtime_completion_action = SDKCompletionAction(
                kind="execute_script" if payload.final_script.strip() else "incomplete",
                selection_origin="model" if completion_origin == "primary_model" else "none",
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
        hygiene_report_dict["pre_execution_script_guard"] = pre_execution_guard
        hygiene_report_dict["pre_final_lesson_guard"] = raw_pre_final_lesson_guard
        hygiene_report_dict["tabular_optimizer_plan_conformance"] = plan_conformance_report
        post_finalizer_files = [str(path) for path in _find_artifacts(output_dir)]
        workbook_semantic_transaction_report: dict[str, Any] = {}
        workbook_evidence_report = review_workbook_output_evidence(
            task_objective=task.task_objective,
            raw_paths=[Path(item["workspace_path"]) for item in manifest],
            processed_files=post_finalizer_files,
            workbook_task_contract=task.workbook_task_contract,
            tabular_ir=tabular_ir,
            semantic_contract={},
            semantic_transaction_report={},
        )
        formula_validation_report = _validate_attempt_formulas(
            payload=payload,
            public_task=task.task_objective,
            output_dir=output_dir,
            input_formula_graphs=input_formula_graphs,
            evidence_store=getattr(probe_owner, "workbook_evidence_store", None),
        )
        _write_json(attempt_dir / "formula_validation.json", formula_validation_report)
        workbook_artifact_diff_report = _validate_attempt_workbook_artifact_diff(
            payload=payload,
            manifest=manifest,
            output_dir=output_dir,
        )
        _write_json(
            attempt_dir / "workbook_artifact_diff.json",
            workbook_artifact_diff_report,
        )
        if config.legacy_shadow_diagnostics:
            try:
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
            except Exception as exc:
                semantic_risk_report = _failed_legacy_report("semantic_risk", exc)
        else:
            semantic_risk_report = _disabled_legacy_report("semantic_risk")
        basic_accepted = output_artifact_contract_report.get("status") == "passed"
        input_unchanged = _workspace_inputs_unchanged(manifest)
        semantic_gate_valid = _authorized_validation_valid(semantic_risk_report)
        workbook_evidence_valid = _authorized_validation_valid(workbook_evidence_report)
        formula_validation_valid = _authorized_validation_valid(formula_validation_report)
        workbook_artifact_diff_valid = _authorized_validation_valid(
            workbook_artifact_diff_report
        )
        candidate_probe_validation = dict(payload.candidate_probe_validation or {})
        candidate_infrastructure_unknown = bool(
            candidate_probe_validation.get("infrastructure_unknown")
        )
        candidate_probe_valid = _candidate_execution_evidence_valid(
            candidate_probe_validation,
            outer_execution_ok=execution.ok,
            output_contract_passed=basic_accepted,
            input_unchanged=input_unchanged,
        )
        if candidate_probe_validation.get("probe_used"):
            candidate_probe_validation["outer_execution_verified"] = bool(
                execution.ok and basic_accepted and input_unchanged
            )
            payload.candidate_probe_validation = candidate_probe_validation
        runtime_safety_accepted = bool(
            basic_accepted
            and semantic_gate_valid
            and workbook_evidence_valid
            and formula_validation_valid
            and workbook_artifact_diff_valid
            and input_unchanged
            and candidate_probe_valid
            and not candidate_infrastructure_unknown
        )
        candidate_probe_report = dict(sdk_artifacts.candidate_probe_report or {})
        model_confirmed_submission = _model_confirmed_submission(
            payload,
            candidate_probe_report,
            completion_origin=completion_origin,
        )
        accepted_before_reflection_guard = bool(
            runtime_safety_accepted and model_confirmed_submission
        )
        if config.legacy_shadow_diagnostics:
            try:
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
                        "formula_validation_report": formula_validation_report,
                        "formula_validation_valid": formula_validation_valid,
                        "workbook_artifact_diff_report": workbook_artifact_diff_report,
                        "workbook_artifact_diff_valid": workbook_artifact_diff_valid,
                        "workspace_inputs_unchanged": input_unchanged,
                        "candidate_infrastructure_unknown": candidate_infrastructure_unknown,
                        "public_semantic_checks_valid": workbook_evidence_valid,
                    },
                    public_evidence=_public_evidence_for_run(
                        manifest,
                        task.task_objective,
                        task.workbook_task_contract,
                        profile,
                    ),
                )
                reflection_broadness_report = _reflection_broadness_report(
                    reflection_report
                )
                reflection_report["reflection_broadness_report"] = (
                    reflection_broadness_report
                )
                if not reflection_broadness_report["valid"]:
                    stop_reasons = list(reflection_report.get("stop_reasons") or [])
                    stop_reasons.append(
                        "reflection_replay_too_broad_for_runtime_acceptance"
                    )
                    reflection_report["stop_reasons"] = sorted(
                        set(str(item) for item in stop_reasons if str(item).strip())
                    )
            except Exception as exc:
                reflection_report = _failed_legacy_report("reflection_router", exc)
                reflection_broadness_report = {
                    "valid": True,
                    "status": "diagnostic_error",
                }
        else:
            reflection_report = _disabled_legacy_report("reflection_router")
            reflection_broadness_report = {"valid": True, "status": "disabled"}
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
            workbook_semantic_transaction_report=workbook_semantic_transaction_report,
            workbook_artifact_diff_report=workbook_artifact_diff_report,
            formula_validation_report=formula_validation_report,
            reflection_report=reflection_report,
            payload_parse_reports=list(sdk_artifacts.payload_parse_reports or []),
            candidate_probe_validation=dict(payload.candidate_probe_validation or {}),
            candidate_probe_report=candidate_probe_report,
            plan_conformance_report=plan_conformance_report,
            operation_graph_validation=payload.operation_graph_validation,
            artifact_hashes=_artifact_hashes(output_dir),
            completion_origin=completion_origin,
            runtime_safety_accepted=runtime_safety_accepted,
            model_confirmed_submission=model_confirmed_submission,
            accepted_for_runtime=accepted,
            candidate_origin=dual_initial_origin,
            candidate_output_dir=str(output_dir),
            input_unchanged=input_unchanged,
            completion_action=runtime_completion_action.to_dict(),
            candidate_publication=candidate_publication,
        )
        # Semantic quality: independent from runtime acceptance.
        # Even when gate is off and script ran, unresolved issues signal refinement needed.
        semantic_issue_count = (
            len(plan_conformance_report.get("repair_issues") or [])
            + len(formula_validation_report.get("repair_issues") or [])
            + len(formula_validation_report.get("hard_issues") or [])
            + len(workbook_artifact_diff_report.get("repair_issues") or [])
            + len(workbook_artifact_diff_report.get("hard_issues") or [])
            + len((payload.operation_graph_validation or {}).get("issues") or [])
        )
        semantic_ok = semantic_issue_count == 0
        # Only a runtime rejection may start another outer attempt.  Semantic
        # uncertainty remains observable, but it has no authority to regenerate
        # an artifact that already executed and passed deterministic acceptance.
        should_repair = _should_repair_attempt(
            accepted=runtime_safety_accepted,
            candidate_infrastructure_unknown=candidate_infrastructure_unknown,
            dual_initial_origin=dual_initial_origin,
            dual_abstain_repair_in_flight=dual_abstain_repair_in_flight,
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
        repeated_semantic_stop = False
        if should_repair and not dual_initial_origin:
            blocker_signature = _semantic_blocker_signature(attempt)
            if blocker_signature:
                if blocker_signature == previous_semantic_blocker_signature:
                    repeated_semantic_blocker_count += 1
                else:
                    repeated_semantic_blocker_count = 0
                previous_semantic_blocker_signature = blocker_signature
                repeated_semantic_stop = bool(
                    sdk_cfg.max_repeated_semantic_blockers > 0
                    and repeated_semantic_blocker_count
                    >= sdk_cfg.max_repeated_semantic_blockers
                )
                if repeated_semantic_stop:
                    semantic_early_stop = {
                        "schema_version": "dataflow.sdk_semantic_early_stop.v1",
                        "reason": "unchanged_public_semantic_blockers_after_repair",
                        "attempt_index": attempt.attempt_index,
                        "repeat_count": repeated_semantic_blocker_count,
                        "repeat_limit": sdk_cfg.max_repeated_semantic_blockers,
                        "blocker_signature": list(blocker_signature),
                    }
                    attempt.reflection_report["semantic_repair_stop"] = semantic_early_stop
        attempts.append(attempt)
        if dual_initial_origin:
            dual_candidate_attempts[dual_initial_origin] = attempt
        _write_json(attempt_dir / "attempt.json", asdict(attempt))
        _write_json(attempt_dir / "model_operation_plan.json", payload.operation_plan)
        _write_json(
            attempt_dir / "operation_plan_metadata.json",
            {
                "schema_version": "dataflow.processing.operation_plan_metadata.v2",
                "source": payload.operation_plan_source,
                "node_count": len(payload.operation_plan or []),
                "typed_operation_graph_present": payload.operation_graph is not None,
                "operation_graph_validation": payload.operation_graph_validation,
                "legacy_plan_compatibility_view": payload.operation_graph is not None,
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
        if repeated_semantic_stop:
            break
        if candidate_infrastructure_unknown:
            break
        # Phase 8: track consecutive provider timeouts and stop early. Repair
        # cannot fix an infrastructure timeout, and each extra attempt burns a
        # full task-timeout window. Only count true provider/runtime timeouts.
        if not accepted and _transient_provider_error_attempt(attempt):
            consecutive_provider_timeouts += 1
        else:
            consecutive_provider_timeouts = 0
        if not accepted and _permanent_provider_error_attempt(attempt):
            # Credentials, quota, and model access cannot be repaired by a new
            # semantic session. Stop before nested retries multiply calls.
            break
        # Provider transport recovery is handled at the request boundary
        # above.  Do not turn a diagnostic AttemptResult into another outer
        # solution attempt: that used to multiply cost and create a/N/s.py
        # records for calls that never produced a model payload.
        if (
            not accepted
            and consecutive_provider_timeouts >= max_consecutive_timeouts
        ):
            # Give up on this task: repeated provider timeouts are an
            # infrastructure limit, not a repairable table-semantics failure.
            break
        # Semantic uncertainty remains audit data; only an objective runtime
        # rejection may start a fresh provider session.
        if not _should_continue_outer_attempt(
            accepted=runtime_safety_accepted,
            repair_authorized=should_repair,
        ):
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
    candidate_ledger_report: dict[str, Any] = {}
    if task_outcome:
        selected = None
    elif dual_candidate_enabled:
        selected = dual_selected_attempt
    else:
        ledger_candidates = [
            _attempt_public_candidate(
                candidate_id=f"attempt_{attempt.attempt_index}",
                origin=CandidateOrigin.MONOLITHIC,
                attempt=attempt,
                task_evidence=dual_task_evidence,
            )
            for attempt in attempts
        ]
        ledger_decision = select_candidate_ledger(
            ledger_candidates,
            dual_task_evidence,
            minimum_coverage=0.0,
        )
        selected = (
            int(ledger_decision.selected_candidate_id.rsplit("_", 1)[-1])
            if ledger_decision.selected_candidate_id
            else None
        )
        candidate_ledger_report = {
            "schema_version": "dataflow.processing.candidate_ledger.v1",
            "selected_candidate_id": ledger_decision.selected_candidate_id,
            "selected_attempt": selected,
            "reason": ledger_decision.reason,
            "events": [asdict(event) for event in ledger_decision.events],
            "evaluations": [
                {
                    "candidate_id": evaluation.candidate_id,
                    "eligible": evaluation.eligible,
                    "selectable": evaluation.selectable,
                    "coverage": evaluation.coverage,
                    "support_score": evaluation.support_score,
                    "hard_rejections": list(evaluation.hard_rejections),
                    "unresolved_dimensions": [
                        dimension.value for dimension in evaluation.unresolved_dimensions
                    ],
                }
                for evaluation in ledger_decision.evaluations
            ],
        }
        _write_json(run_dir / "candidate_ledger.json", candidate_ledger_report)
    termination_report = (
        {
            "schema_version": "dataflow.sdk_run_termination.v1",
            "reason": "accepted_candidate",
            "selected_attempt": selected,
        }
        if selected is not None
        else semantic_early_stop
        or {
            "schema_version": "dataflow.sdk_run_termination.v1",
            "reason": (
                "provider_request_recovery_exhausted"
                if provider_recovery_exhausted
                else
                "model_confirmation_missing"
                if any(
                    attempt.runtime_safety_accepted
                    and not attempt.model_confirmed_submission
                    for attempt in attempts
                )
                else "consecutive_provider_timeouts"
                if consecutive_provider_timeouts >= max_consecutive_timeouts
                else "attempt_budget_exhausted"
            ),
            "attempt_count": len(attempts),
            "provider_request_event_count": len(request_events),
        }
    )
    if submission_event_ack:
        termination_report = {
            **termination_report,
            "submission_event": submission_event_ack,
        }
    if request_events:
        termination_report = {
            **termination_report,
            "provider_request_recovery": {
                "event_count": len(request_events),
                "recovery_budget": provider_runtime_error_extra_budget,
                "recovery_used": provider_runtime_error_extras_used,
                "exhausted": provider_recovery_exhausted,
                "cost_status": "unknown_for_failed_requests",
            },
        }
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
    selected_record = next(
        (attempt for attempt in attempts if attempt.attempt_index == selected),
        None,
    )
    recovery_record = None
    if selected_record is None and not task_outcome:
        for attempt in attempts:
            contract = next(
                (
                    report
                    for report in attempt.finalizer_reports
                    if isinstance(report, dict)
                    and report.get("schema_version")
                    == "dataflow.sdk_output_artifact_contract.v1"
                    and report.get("status") in {"passed", "recoverable"}
                    and report.get("accepted_artifacts")
                ),
                {},
            )
            if contract:
                recovery_record = attempt
                break
    artifact_record = selected_record or recovery_record
    if (
        selected_record is not None
        and submission_probe_session is not None
        and hasattr(submission_probe_session, "pending_submission")
        and hasattr(submission_probe_session, "acknowledge_submission_event")
    ):
        pending_event = submission_probe_session.pending_submission()
        publication = selected_record.candidate_publication or {}
        if (
            isinstance(pending_event, dict)
            and pending_event
            and str(publication.get("status") or "") == "published"
            and str(publication.get("candidate_id") or "")
            == str(pending_event.get("candidate_id") or "")
        ):
            submission_probe_session.acknowledge_submission_event()
            submission_event_ack = {
                "status": "consumed",
                "candidate_id": str(pending_event.get("candidate_id") or ""),
                "reason": "candidate_published_once",
            }
        elif isinstance(pending_event, dict) and pending_event:
            submission_event_ack = {
                "status": "ready",
                "candidate_id": str(pending_event.get("candidate_id") or ""),
                "reason": "publication_not_confirmed",
            }
    # The durable acknowledgement is resolved after candidate publication is
    # inspected.  Keep the final termination report in sync with that fact;
    # the earlier provisional report is intentionally immutable for the audit
    # trail, but the returned run summary must not omit a consumed finish.
    if submission_event_ack:
        termination_report = {
            **termination_report,
            "submission_event": dict(submission_event_ack),
        }
    selected_output_dir = (
        str(Path(artifact_record.candidate_output_dir).resolve())
        if artifact_record is not None and artifact_record.candidate_output_dir
        else ""
    )
    selected_contract_report = next(
        (
            report
            for report in (artifact_record.finalizer_reports if artifact_record is not None else [])
            if isinstance(report, dict)
            and report.get("schema_version") == "dataflow.sdk_output_artifact_contract.v1"
            and report.get("status") in {"passed", "recoverable"}
        ),
        {},
    )
    selected_artifacts = [
        str(Path(path).resolve())
        for path in selected_contract_report.get("accepted_artifacts", [])
        if Path(path).is_file()
    ]
    artifact_recovery = (
        {
            "status": "fallback_artifact_retained_without_success_claim",
            "attempt_index": recovery_record.attempt_index,
            "execution_returncode": (
                recovery_record.execution_result.get("returncode")
                if isinstance(recovery_record.execution_result, dict)
                else None
            ),
            "artifact_paths": list(selected_artifacts),
            "policy": (
                "the earliest readable failed-attempt artifact is exposed for audit and downstream "
                "recovery; success remains false and no semantic correctness is inferred"
            ),
        }
        if recovery_record is not None
        else {
            "status": "not_needed" if selected_record is not None else "no_readable_artifact",
            "artifact_paths": list(selected_artifacts),
        }
    )
    if recovery_record is not None:
        termination_report = {
            **termination_report,
            "artifact_recovery": artifact_recovery,
        }
    result = StandaloneRunResult(
        task_id=task.task_id,
        run_dir=str(run_dir),
        attempts=attempts,
        success=selected is not None,
        selected_attempt=selected,
        selected_output_dir=selected_output_dir,
        selected_artifacts=selected_artifacts,
        artifact_recovery=artifact_recovery,
        sdk_usage=combined_artifacts.usage,
        transcript_path=str(transcript_path),
        memory_snapshot=memory_snapshot,
        experience_replay_summary=experience_replay_summary,
        memory_attribution=memory_attribution,
        tabular_ir_path=str(tabular_ir_path),
        optimizer_plan_path=str(optimizer_plan_path),
        schema_plan_path=str(schema_plan_path),
        public_profile_path=str(public_profile_path),
        workbook_semantic_contract_path=str(semantic_contract_path),
        input_formula_graph_path=str(input_formula_graph_path),
        sheet_role_report_path=str(sheet_role_report_path),
        node_model_manifest=sdk_cfg.node_model_manifest(),
        incremental_execution_path=str(
            run_dir / _PRIVATE_INCREMENTAL_DIR / _PRIVATE_INCREMENTAL_REPORT_NAME
        ),
        incremental_execution_used=bool(incremental_result is not None and incremental_result.success),
        dual_candidate_selection=dual_candidate_selection,
        candidate_ledger=candidate_ledger_report,
        latency_breakdown=latency_breakdown,
        termination_report=termination_report,
        request_events=list(request_events),
        task_outcome=task_outcome or {"status": "completed" if selected is not None else "failed"},
    )
    _write_json(run_dir / "run_summary.json", result.to_dict())
    _write_json(
        request_events_path,
        {
            "schema_version": "dataflow.processing.provider_request_events.v1",
            "task_id": str(task.task_id),
            "events": request_events,
            "status": (
                "exhausted"
                if provider_recovery_exhausted
                else "recorded"
                if request_events
                else "none"
            ),
            "recovery_budget": provider_runtime_error_extra_budget,
            "recovery_used": provider_runtime_error_extras_used,
        },
    )
    run_manifest.update(
        {
            "status": result.task_outcome.get("status", "completed"),
            "success": result.success,
            "selected_attempt": result.selected_attempt,
            "selected_output_dir": result.selected_output_dir,
            "selected_artifacts": result.selected_artifacts,
            "usage": combined_artifacts.usage,
            "total_cost_usd": combined_artifacts.total_cost_usd,
            "termination": termination_report,
            "latency": latency_breakdown,
            "provider_request_events": {
                "path": "request_events.json",
                "schema_version": "dataflow.processing.provider_request_events.v1",
                "count": len(request_events),
                "recovery_budget": provider_runtime_error_extra_budget,
                "recovery_used": provider_runtime_error_extras_used,
                "status": (
                    "exhausted"
                    if provider_recovery_exhausted
                    else "recorded"
                    if request_events
                    else "none"
                ),
            },
        }
    )
    _write_json(run_dir / "run_manifest.json", run_manifest)
    return result
