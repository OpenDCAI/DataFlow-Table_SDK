from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
from pathlib import Path
from typing import Any

from tableflows.processing.artifact_secret_scan import (
    build_artifact_secret_scan_report,
    write_artifact_secret_scan_report,
)
from tableflows.processing.completion_audit import build_completion_audit, write_completion_audit
from tableflows.processing.experiment_plan import DEFAULT_ABLATION_PRESETS
from tableflows.processing.experiment_plan_runner import (
    build_preflight_report,
    execute_plan_runs,
    expected_outcomes_dirs,
    load_plan,
    select_plan_runs,
    write_post_run_reports,
)
from tableflows.processing.final_report import build_final_report, write_final_report
from tableflows.processing.source_guard import current_git_provenance
from tableflows.processing.split_design_audit import build_split_design_audit, write_split_design_audit
from tableflows.processing.workflow_search import (
    build_workflow_search_report,
    write_workflow_search_report,
)


def build_experiment_suite(
    *,
    suite_name: str,
    plan_paths: list[str | Path],
    output_dir: str | Path,
    inventory_paths: list[str | Path] | None = None,
    source_guard_paths: list[str | Path] | None = None,
    required_datasets: list[str] | None = None,
    required_models: list[str] | None = None,
    outcomes_root: str | Path = "outcomes",
    preset: str | None = None,
    split: str | None = None,
    model: str | None = None,
    limit_per_plan: int | None = None,
) -> dict[str, Any]:
    root = Path(output_dir)
    root.mkdir(parents=True, exist_ok=True)
    plan_records = []
    ablation_reports = []
    checkpoints = []
    preflights = []
    for plan_path in plan_paths:
        plan_path = Path(plan_path)
        plan = load_plan(plan_path)
        selected_runs = select_plan_runs(
            plan,
            split=split,
            preset=preset,
            model=model,
            limit=limit_per_plan,
        )
        dataset_name = str(plan.get("dataset_name") or plan_path.stem)
        plan_dir = root / _slug(dataset_name)
        preflight_path = plan_dir / "preflight.json"
        post = write_post_run_reports(
            plan_path=plan_path,
            selected_runs=selected_runs,
            report_dir=plan_dir,
            preflight_path=preflight_path,
            outcomes_root=outcomes_root,
        )
        preflight = build_preflight_report(
            plan_path=plan_path,
            selected_runs=selected_runs,
            execute=False,
            source_guard_paths=source_guard_paths or [],
        )
        preflight_path.write_text(json.dumps(preflight, indent=2, ensure_ascii=False), encoding="utf-8")
        preflights.append(str(preflight_path))
        ablation_reports.append(post["ablation_report_json"])
        checkpoints.append(post["checkpoint"])
        plan_records.append(
            {
                "plan_path": str(plan_path),
                "dataset_name": dataset_name,
                "selected_run_count": len(selected_runs),
                "selected_run_ids": [run.get("run_id") for run in selected_runs],
                "selected_run_specs": [
                    {
                        "run_id": run.get("run_id"),
                        "dataset_name": run.get("dataset_name"),
                        "model": run.get("model"),
                        "workflow_preset": run.get("workflow_preset"),
                        "split": run.get("split"),
                        "fold": run.get("fold"),
                    }
                    for run in selected_runs
                ],
                "expected_outcomes_dirs": expected_outcomes_dirs(
                    selected_runs=selected_runs,
                    outcomes_root=outcomes_root,
                ),
                "preflight_path": str(preflight_path),
                "post_run_report_dir": str(plan_dir),
                "ablation_report": post["ablation_report_json"],
                "checkpoint": post["checkpoint"],
            }
        )

    matrix_coverage = _suite_matrix_coverage(
        plan_records=plan_records,
        required_datasets=required_datasets or [],
        required_models=required_models or [],
    )
    final_report = build_final_report(
        ablation_report_paths=ablation_reports,
        checkpoint_paths=checkpoints,
        title=f"{suite_name} Clean Evidence Report",
    )
    final_json = root / "final_report.json"
    final_md = root / "final_report.md"
    with final_json.open("w", encoding="utf-8") as handle:
        write_final_report(final_report, "json", handle)
    with final_md.open("w", encoding="utf-8") as handle:
        write_final_report(final_report, "markdown", handle)
    workflow_search_json = root / "workflow_search.json"
    workflow_search_md = root / "workflow_search.md"
    workflow_search = build_workflow_search_report(final_report_paths=[final_json])
    with workflow_search_json.open("w", encoding="utf-8") as handle:
        write_workflow_search_report(workflow_search, "json", handle)
    with workflow_search_md.open("w", encoding="utf-8") as handle:
        write_workflow_search_report(workflow_search, "markdown", handle)

    completion_json = root / "completion_audit.json"
    completion_md = root / "completion_audit.md"
    execution_manifest_path = root / "suite_execution_manifest.json"
    secret_scan_path = root / "artifact_secret_scan.json"
    split_design_path = root / "split_design_audit.json"
    suite = {
        "schema_version": "p6.experiment_suite.v1",
        "suite_name": suite_name,
        "output_dir": str(root),
        "git_provenance": _git_provenance(),
        "filters": {
            "preset": preset,
            "split": split,
            "model": model,
            "limit_per_plan": limit_per_plan,
        },
        "plan_count": len(plan_records),
        "selected_run_count": sum(int(item["selected_run_count"]) for item in plan_records),
        "plans": plan_records,
        "reports": {
            "final_report_json": str(final_json),
            "final_report_markdown": str(final_md),
            "workflow_search_json": str(workflow_search_json),
            "workflow_search_markdown": str(workflow_search_md),
            "completion_audit_json": str(completion_json),
            "completion_audit_markdown": str(completion_md),
            "suite_execution_manifest_json": str(execution_manifest_path),
            "artifact_secret_scan_json": str(secret_scan_path),
            "split_design_audit_json": str(split_design_path),
        },
        "audit_inputs": {
            "inventory_paths": [str(path) for path in inventory_paths or []],
            "source_guard_paths": [str(path) for path in source_guard_paths or []],
            "required_datasets": required_datasets or [],
            "required_models": required_models or [],
        },
        "matrix_coverage": matrix_coverage,
        "guardrails": {
            "suite_only_no_model_calls": True,
            "requires_lab_api_for_execution": True,
            "contains_hidden_or_evaluator_feedback": False,
            "official_evaluator_score_drives_repair": False,
        },
    }
    suite_path = root / "suite_manifest.json"
    suite_path.write_text(json.dumps(suite, indent=2, ensure_ascii=False), encoding="utf-8")
    execution_manifest = build_suite_execution_manifest(
        suite_manifest_path=suite_path,
        batch_size=10,
        batch_strategy="balanced",
    )
    write_suite_execution_manifest(execution_manifest, execution_manifest_path)
    split_manifest_paths = sorted(
        {
            str((load_plan(plan_record["plan_path"]) or {}).get("split_manifest"))
            for plan_record in plan_records
            if plan_record.get("plan_path")
        }
    )
    split_design = build_split_design_audit(split_manifest_paths)
    with split_design_path.open("w", encoding="utf-8") as handle:
        write_split_design_audit(split_design, handle)
    secret_scan = build_artifact_secret_scan_report([root])
    with secret_scan_path.open("w", encoding="utf-8") as handle:
        write_artifact_secret_scan_report(secret_scan, handle)
    completion = build_completion_audit(
        final_report_paths=[final_json],
        checkpoint_paths=checkpoints,
        inventory_paths=inventory_paths or [],
        source_guard_paths=source_guard_paths or [],
        secret_scan_paths=[secret_scan_path],
        split_design_paths=[split_design_path],
        workflow_search_paths=[workflow_search_json],
        suite_manifest_paths=[suite_path],
        execution_manifest_paths=[execution_manifest_path],
        required_datasets=required_datasets,
        required_models=required_models,
    )
    with completion_json.open("w", encoding="utf-8") as handle:
        write_completion_audit(completion, "json", handle)
    with completion_md.open("w", encoding="utf-8") as handle:
        write_completion_audit(completion, "markdown", handle)
    return suite


def _suite_matrix_coverage(
    *,
    plan_records: list[dict[str, Any]],
    required_datasets: list[str],
    required_models: list[str],
) -> dict[str, Any]:
    required_splits = ("train", "inner_validation", "outer_holdout")
    required_presets = tuple(DEFAULT_ABLATION_PRESETS)
    present: dict[tuple[str, str, str], set[str]] = {}
    dataset_names = sorted({str(record.get("dataset_name")) for record in plan_records if record.get("dataset_name")})
    run_count = 0
    for record in plan_records:
        dataset = str(record.get("dataset_name") or "")
        run_specs = record.get("selected_run_specs") or []
        if not run_specs:
            run_specs = [
                _parse_suite_run_id(str(run_id), dataset_names)
                for run_id in record.get("selected_run_ids", []) or []
            ]
        for run_spec in run_specs:
            parsed = _normalize_suite_run_spec(run_spec, dataset)
            if not parsed:
                continue
            run_count += 1
            present.setdefault(
                (parsed["dataset_name"], parsed["model"], parsed["split"]),
                set(),
            ).add(parsed["workflow_preset"])

    dataset_targets = required_datasets or dataset_names
    model_targets = [str(model) for model in required_models] or sorted(
        {model for _, model, _ in present}
    )
    cells = []
    for required_dataset in dataset_targets:
        matched_datasets = [
            dataset for dataset in dataset_names if _matches_suite_dataset(required_dataset, dataset)
        ]
        for dataset in matched_datasets or [str(required_dataset)]:
            for model in model_targets:
                for split in required_splits:
                    presets = set(present.get((dataset, model, split), set()))
                    missing = [preset for preset in required_presets if preset not in presets]
                    cells.append(
                        {
                            "required_dataset": str(required_dataset),
                            "dataset_name": dataset,
                            "model": model,
                            "split": split,
                            "present_presets": sorted(presets),
                            "missing_presets": missing,
                            "complete": not missing,
                        }
                    )
    missing_cells = [cell for cell in cells if not cell["complete"]]
    return {
        "required_datasets": [str(dataset) for dataset in dataset_targets],
        "required_models": model_targets,
        "required_splits": list(required_splits),
        "required_presets": list(required_presets),
        "selected_run_count": run_count,
        "complete_cell_count": len(cells) - len(missing_cells),
        "missing_cell_count": len(missing_cells),
        "complete": bool(cells) and not missing_cells,
        "missing_cells": missing_cells[:30],
    }


def _normalize_suite_run_spec(run_spec: Any, fallback_dataset: str) -> dict[str, str] | None:
    if not isinstance(run_spec, dict):
        return None
    dataset = str(run_spec.get("dataset_name") or fallback_dataset)
    model = str(run_spec.get("model") or "")
    preset = str(run_spec.get("workflow_preset") or "")
    split = str(run_spec.get("split") or "")
    if not dataset or not model or not preset or not split:
        return None
    return {
        "dataset_name": dataset,
        "model": model,
        "workflow_preset": preset,
        "split": split,
    }


def _parse_suite_run_id(run_id: str, dataset_names: list[str]) -> dict[str, str] | None:
    slug_to_dataset = {_slug(dataset): dataset for dataset in dataset_names}
    for dataset_slug, dataset_name in sorted(slug_to_dataset.items(), key=lambda item: len(item[0]), reverse=True):
        prefix = f"{dataset_slug}_"
        if not run_id.startswith(prefix):
            continue
        rest = run_id[len(prefix) :]
        for split in ("inner_validation", "outer_holdout", "train"):
            marker = f"_{split}_"
            if marker not in rest:
                continue
            before_split = rest.split(marker, 1)[0]
            for preset in sorted(DEFAULT_ABLATION_PRESETS, key=len, reverse=True):
                suffix = f"_{preset}"
                if not before_split.endswith(suffix):
                    continue
                model = before_split[: -len(suffix)]
                if not model:
                    return None
                return {
                    "dataset_name": dataset_name,
                    "model": model,
                    "workflow_preset": preset,
                    "split": split,
                }
    return None


def run_experiment_suite(
    *,
    suite_manifest_path: str | Path,
    execute: bool = False,
    rerun_completed: bool = False,
    max_runs: int | None = None,
    batch_strategy: str = "sequential",
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    if batch_strategy not in {"sequential", "balanced"}:
        raise ValueError(f"unsupported batch strategy: {batch_strategy}")
    suite_path = Path(suite_manifest_path)
    suite = json.loads(suite_path.read_text(encoding="utf-8"))
    current_env, project_env_loaded = _effective_env(env)
    api_guard = _api_guard(
        current_env,
        project_env_checked=env is None,
        project_env_loaded=project_env_loaded,
    )
    source_guard = _source_guard_gate((suite.get("audit_inputs", {}) or {}).get("source_guard_paths", []) or [])
    plan_contexts = []
    for plan_record in suite.get("plans", []) or []:
        plan_path = plan_record.get("plan_path")
        run_ids = [str(item) for item in plan_record.get("selected_run_ids", []) or []]
        plan = load_plan(plan_path)
        selected_runs_all = select_plan_runs(plan, run_id=run_ids)
        resume_runs = _filter_runs_for_resume(
            plan_record=plan_record,
            selected_runs=selected_runs_all,
            rerun_completed=rerun_completed,
        )
        plan_contexts.append(
            {
                "plan_record": plan_record,
                "plan_path": plan_path,
                "selected_runs_all": selected_runs_all,
                "resume_runs": resume_runs,
            }
        )

    selected_by_plan = _select_suite_batch(
        plan_contexts=plan_contexts,
        max_runs=max_runs,
        batch_strategy=batch_strategy,
    )
    strict_sdk_gate = _strict_sdk_gate(selected_by_plan)
    command_binding_gate = _command_binding_gate(selected_by_plan)
    artifact_secret_scan = _artifact_secret_scan_gate(suite)
    split_design = _split_design_gate(suite)
    plan_results = []
    execution_allowed = (
        bool(api_guard.get("execution_allowed", False))
        and bool(source_guard.get("execution_allowed", False))
        and bool(strict_sdk_gate.get("execution_allowed", False))
        and bool(command_binding_gate.get("execution_allowed", False))
        and bool(artifact_secret_scan.get("execution_allowed", False))
        and bool(split_design.get("execution_allowed", False))
    )
    for index, context in enumerate(plan_contexts):
        plan_record = context["plan_record"]
        plan_path = context["plan_path"]
        selected_runs_all = context["selected_runs_all"]
        resume_runs = context["resume_runs"]
        selected_runs = selected_by_plan.get(index, [])
        preflight = build_preflight_report(
            plan_path=plan_path,
            selected_runs=selected_runs,
            execute=execute,
            env=current_env,
            source_guard_paths=(suite.get("audit_inputs", {}) or {}).get("source_guard_paths", []),
        )
        plan_allowed = bool(preflight.get("execution_allowed", False))
        execution_allowed = execution_allowed and plan_allowed
        results = []
        if (
            execute
            and plan_allowed
            and source_guard.get("execution_allowed")
            and api_guard.get("execution_allowed")
            and strict_sdk_gate.get("execution_allowed")
            and command_binding_gate.get("execution_allowed")
            and artifact_secret_scan.get("execution_allowed")
            and split_design.get("execution_allowed")
        ):
            results = execute_plan_runs(
                plan_path=plan_path,
                selected_runs=selected_runs,
                env=current_env,
                cwd=Path.cwd(),
            )
        plan_results.append(
            {
                "dataset_name": plan_record.get("dataset_name"),
                "plan_path": plan_path,
                "selected_run_count": len(selected_runs),
                "suite_run_count": len(selected_runs_all),
                "skipped_completed_count": max(0, len(selected_runs_all) - len(resume_runs)),
                "resume_selected_count": len(resume_runs),
                "throttled_count": max(0, len(resume_runs) - len(selected_runs)),
                "batch_strategy": batch_strategy,
                "preflight": preflight,
                "execution_results": results,
                "post_run_report_dir": plan_record.get("post_run_report_dir"),
            }
        )
        preflight_path = Path(plan_record.get("preflight_path") or Path(plan_record.get("post_run_report_dir")) / "preflight.json")
        preflight_path.parent.mkdir(parents=True, exist_ok=True)
        preflight_path.write_text(json.dumps(preflight, indent=2, ensure_ascii=False), encoding="utf-8")
        write_post_run_reports(
            plan_path=plan_path,
            selected_runs=selected_runs,
            report_dir=plan_record.get("post_run_report_dir"),
            preflight_path=preflight_path,
            outcomes_root=_infer_outcomes_root(plan_record),
        )

    refreshed = build_experiment_suite(
        suite_name=suite.get("suite_name", "experiment_suite"),
        plan_paths=[item.get("plan_path") for item in suite.get("plans", []) or []],
        output_dir=suite.get("output_dir") or suite_path.parent,
        inventory_paths=(suite.get("audit_inputs", {}) or {}).get("inventory_paths", []),
        source_guard_paths=(suite.get("audit_inputs", {}) or {}).get("source_guard_paths", []),
        required_datasets=(suite.get("audit_inputs", {}) or {}).get("required_datasets", []) or None,
        required_models=(suite.get("audit_inputs", {}) or {}).get("required_models", []) or None,
        outcomes_root=_infer_suite_outcomes_root(suite),
        preset=(suite.get("filters", {}) or {}).get("preset"),
        split=(suite.get("filters", {}) or {}).get("split"),
        model=(suite.get("filters", {}) or {}).get("model"),
        limit_per_plan=(suite.get("filters", {}) or {}).get("limit_per_plan"),
    )
    run_report = {
        "schema_version": "p6.experiment_suite_run.v1",
        "suite_manifest_path": str(suite_path),
        "execute_requested": execute,
        "execution_allowed": execution_allowed,
        "rerun_completed": rerun_completed,
        "max_runs": max_runs,
        "batch_strategy": batch_strategy,
        "api_guard": api_guard,
        "source_guard": source_guard,
        "strict_sdk_gate": strict_sdk_gate,
        "command_binding_gate": command_binding_gate,
        "artifact_secret_scan": artifact_secret_scan,
        "split_design": split_design,
        "plan_results": plan_results,
        "refreshed_suite_manifest": str(Path(refreshed["output_dir"]) / "suite_manifest.json"),
        "guardrails": {
            "requires_lab_api_for_execution": True,
            "refuses_personal_api_keys": True,
            "requires_source_guard_for_execution": True,
            "requires_strict_sdk_nodes_for_execution": True,
            "requires_artifact_secret_scan_for_execution": True,
            "requires_split_design_for_execution": True,
            "official_evaluator_score_drives_repair": False,
        },
    }
    run_path = Path(refreshed["output_dir"]) / ("suite_execute_report.json" if execute else "suite_preflight_report.json")
    run_path.write_text(json.dumps(run_report, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    return run_report


def build_suite_status(
    *,
    suite_manifest_path: str | Path,
    max_pending_commands: int = 20,
    batch_strategy: str = "sequential",
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    if batch_strategy not in {"sequential", "balanced"}:
        raise ValueError(f"unsupported batch strategy: {batch_strategy}")
    suite_path = Path(suite_manifest_path)
    suite = json.loads(suite_path.read_text(encoding="utf-8"))
    plan_statuses = []
    totals = {
        "run_count": 0,
        "completed_count": 0,
        "pending_count": 0,
        "empty_count": 0,
        "error_count": 0,
    }
    pending_by_plan: list[list[dict[str, Any]]] = []
    pending_runs_by_plan: dict[int, list[dict[str, Any]]] = {}
    for plan_record in suite.get("plans", []) or []:
        plan_index = len(plan_statuses)
        plan = load_plan(plan_record.get("plan_path"))
        runs_by_id = {str(run.get("run_id")): run for run in plan.get("runs", []) or [] if isinstance(run, dict)}
        run_ids = [str(item) for item in plan_record.get("selected_run_ids", []) or []]
        outcome_dirs = [str(item) for item in plan_record.get("expected_outcomes_dirs", []) or []]
        records = []
        plan_pending: list[dict[str, Any]] = []
        for index, run_id in enumerate(run_ids):
            outcome_dir = Path(outcome_dirs[index]) if index < len(outcome_dirs) else Path("")
            record = _suite_run_status(
                run_id=run_id,
                outcome_dir=outcome_dir,
                command=runs_by_id.get(run_id, {}).get("command", []),
            )
            records.append(record)
            totals["run_count"] += 1
            totals[f"{record['status']}_count"] = totals.get(f"{record['status']}_count", 0) + 1
            if record["status"] == "pending":
                pending_runs_by_plan.setdefault(plan_index, []).append(runs_by_id.get(run_id, {}))
                plan_pending.append(
                    {
                        "run_id": run_id,
                        "dataset_name": plan_record.get("dataset_name"),
                        "command": record.get("command", []),
                    }
                )
        pending_by_plan.append(plan_pending)
        plan_statuses.append(
            {
                "dataset_name": plan_record.get("dataset_name"),
                "plan_path": plan_record.get("plan_path"),
                "run_count": len(records),
                "completed_count": sum(int(item["status"] == "completed") for item in records),
                "pending_count": sum(int(item["status"] == "pending") for item in records),
                "empty_count": sum(int(item["status"] == "empty") for item in records),
                "error_count": sum(int(item["status"] == "error") for item in records),
                "runs": records,
            }
        )
    pending_commands = _select_pending_commands(
        pending_by_plan=pending_by_plan,
        max_pending_commands=max_pending_commands,
        batch_strategy=batch_strategy,
    )
    execution_readiness = _suite_execution_readiness(
        suite=suite,
        selected_by_plan=pending_runs_by_plan,
        env=env,
    )
    return {
        "schema_version": "p6.experiment_suite_status.v1",
        "suite_manifest_path": str(suite_path),
        "suite_name": suite.get("suite_name"),
        "git_provenance": suite.get("git_provenance", {}),
        "status": "complete"
        if totals["run_count"] and totals["completed_count"] == totals["run_count"]
        else "not_started"
        if totals["pending_count"] == totals["run_count"]
        else "in_progress",
        "summary": totals,
        "plans": plan_statuses,
        "matrix_coverage": suite.get("matrix_coverage", {}),
        "next_pending_commands": pending_commands,
        "batch_strategy": batch_strategy,
        "execution_readiness": execution_readiness,
        "guardrails": {
            "status_only_no_model_calls": True,
            "reads_run_summaries_only": True,
            "official_evaluator_score_drives_repair": False,
        },
    }


def _filter_runs_for_resume(
    *,
    plan_record: dict[str, Any],
    selected_runs: list[dict[str, Any]],
    rerun_completed: bool,
) -> list[dict[str, Any]]:
    if rerun_completed:
        return selected_runs
    outcome_dirs = [str(item) for item in plan_record.get("expected_outcomes_dirs", []) or []]
    filtered = []
    for index, run in enumerate(selected_runs):
        outcome_dir = Path(outcome_dirs[index]) if index < len(outcome_dirs) else Path("")
        status = _suite_run_status(
            run_id=str(run.get("run_id") or ""),
            outcome_dir=outcome_dir,
            command=run.get("command", []),
        )
        if status["status"] != "completed":
            filtered.append(run)
    return filtered


def _source_guard_gate(source_guard_paths: list[str | Path]) -> dict[str, Any]:
    reports = []
    current_git = current_git_provenance(Path("."))
    for item in source_guard_paths:
        path = Path(item)
        record: dict[str, Any] = {"path": str(path), "exists": path.exists()}
        try:
            record["json"] = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            record["load_error"] = repr(exc)
            record["json"] = {}
        record["provenance"] = _source_guard_provenance(record.get("json", {}) or {}, current_git)
        reports.append(record)
    statuses = [str((record.get("json", {}) or {}).get("status") or "missing") for record in reports]
    stale_count = sum(
        int((record.get("provenance", {}) or {}).get("status") == "stale")
        for record in reports
    )
    if not reports:
        status = "missing"
        reason = "no source guard report is listed in suite audit_inputs"
    elif any(record.get("load_error") for record in reports):
        status = "fail"
        reason = "a listed source guard report could not be loaded"
    elif stale_count:
        status = "fail"
        reason = "one or more source guard reports do not match the current git state"
    elif all(status == "pass" for status in statuses):
        status = "pass"
        reason = "all source guard reports passed"
    else:
        status = "fail"
        reason = "one or more source guard reports did not pass"
    return {
        "status": status,
        "execution_allowed": status == "pass",
        "reason": reason,
        "report_count": len(reports),
        "stale_source_guard_count": stale_count,
        "reports": [
            {
                "path": record.get("path"),
                "exists": record.get("exists"),
                "status": (record.get("json", {}) or {}).get("status"),
                "load_error": record.get("load_error"),
                "provenance": record.get("provenance"),
            }
            for record in reports
        ],
    }


def _source_guard_provenance(report: dict[str, Any], current_git: dict[str, Any]) -> dict[str, Any]:
    provenance = report.get("git_provenance")
    if not isinstance(provenance, dict) or not provenance:
        return {"status": "not_recorded"}
    expected_commit = str(provenance.get("commit") or "")
    expected_status_hash = str(provenance.get("status_porcelain_sha256") or "")
    actual_commit = str(current_git.get("commit") or "")
    actual_status_hash = str(current_git.get("status_porcelain_sha256") or "")
    matches = bool(expected_commit and actual_commit and expected_commit == actual_commit) and (
        bool(expected_status_hash and actual_status_hash and expected_status_hash == actual_status_hash)
    )
    return {
        "status": "match" if matches else "stale",
        "commit_matches": bool(expected_commit and actual_commit and expected_commit == actual_commit),
        "status_porcelain_sha256_matches": bool(
            expected_status_hash and actual_status_hash and expected_status_hash == actual_status_hash
        ),
    }


def _artifact_secret_scan_gate(suite: dict[str, Any]) -> dict[str, Any]:
    return _single_report_gate(
        path=(suite.get("reports", {}) or {}).get("artifact_secret_scan_json"),
        gate_name="artifact secret scan",
        missing_reason="no artifact secret scan report is listed in suite reports",
        pass_reason="artifact secret scan passed",
        fail_reason="artifact secret scan did not pass",
    )


def _split_design_gate(suite: dict[str, Any]) -> dict[str, Any]:
    return _single_report_gate(
        path=(suite.get("reports", {}) or {}).get("split_design_audit_json"),
        gate_name="split design",
        missing_reason="no split design audit report is listed in suite reports",
        pass_reason="split design audit passed",
        fail_reason="split design audit did not pass",
    )


def _single_report_gate(
    *,
    path: str | Path | None,
    gate_name: str,
    missing_reason: str,
    pass_reason: str,
    fail_reason: str,
) -> dict[str, Any]:
    if not path:
        return {
            "status": "missing",
            "execution_allowed": False,
            "reason": missing_reason,
            "path": None,
            "exists": False,
        }
    item = Path(path)
    record: dict[str, Any] = {
        "path": str(item),
        "exists": item.is_file(),
    }
    try:
        report = json.loads(item.read_text(encoding="utf-8"))
    except Exception as exc:
        record["status"] = "missing" if not item.is_file() else "fail"
        record["execution_allowed"] = False
        record["reason"] = f"{gate_name} report could not be loaded"
        record["load_error"] = repr(exc)
        return record
    status = str(report.get("status") or "missing")
    record.update(
        {
            "status": status,
            "execution_allowed": status == "pass",
            "reason": pass_reason if status == "pass" else fail_reason,
            "summary": report.get("summary", {}),
        }
    )
    return record


def _suite_execution_readiness(
    *,
    suite: dict[str, Any],
    selected_by_plan: dict[int, list[dict[str, Any]]],
    env: dict[str, str] | None,
) -> dict[str, Any]:
    current_env, project_env_loaded = _effective_env(env)
    api_guard = _api_guard(
        current_env,
        project_env_checked=env is None,
        project_env_loaded=project_env_loaded,
    )
    source_guard = _source_guard_gate((suite.get("audit_inputs", {}) or {}).get("source_guard_paths", []) or [])
    strict_sdk_gate = _strict_sdk_gate(selected_by_plan)
    command_binding_gate = _command_binding_gate(selected_by_plan)
    artifact_secret_scan = _artifact_secret_scan_gate(suite)
    split_design = _split_design_gate(suite)
    execution_allowed = (
        bool(api_guard.get("execution_allowed", False))
        and bool(source_guard.get("execution_allowed", False))
        and bool(strict_sdk_gate.get("execution_allowed", False))
        and bool(command_binding_gate.get("execution_allowed", False))
        and bool(artifact_secret_scan.get("execution_allowed", False))
        and bool(split_design.get("execution_allowed", False))
    )
    blocking_reasons = []
    if not api_guard.get("execution_allowed"):
        blocking_reasons.append(str(api_guard.get("reason") or "API guard did not pass"))
    if not source_guard.get("execution_allowed"):
        blocking_reasons.append(str(source_guard.get("reason") or "source guard did not pass"))
    if not strict_sdk_gate.get("execution_allowed"):
        blocking_reasons.append(str(strict_sdk_gate.get("reason") or "strict SDK gate did not pass"))
    if not command_binding_gate.get("execution_allowed"):
        blocking_reasons.append(str(command_binding_gate.get("reason") or "command binding gate did not pass"))
    if not artifact_secret_scan.get("execution_allowed"):
        blocking_reasons.append(str(artifact_secret_scan.get("reason") or "artifact secret scan did not pass"))
    if not split_design.get("execution_allowed"):
        blocking_reasons.append(str(split_design.get("reason") or "split design audit did not pass"))
    return {
        "execution_allowed": execution_allowed,
        "blocking_reasons": blocking_reasons,
        "api_guard": api_guard,
        "source_guard": source_guard,
        "strict_sdk_gate": strict_sdk_gate,
        "command_binding_gate": command_binding_gate,
        "artifact_secret_scan": artifact_secret_scan,
        "split_design": split_design,
    }


def _effective_env(env: dict[str, str] | None) -> tuple[dict[str, str], bool]:
    if env is not None:
        return dict(env), False
    loaded = False
    try:
        from tableagent.env import load_project_env

        loaded = bool(load_project_env(override=False))
    except Exception:
        loaded = False
    return dict(os.environ), loaded


def _api_guard(
    current_env: dict[str, str],
    *,
    project_env_checked: bool = False,
    project_env_loaded: bool = False,
) -> dict[str, Any]:
    lab_keys_present = [key for key in ("DF_API_KEY", "QDF_API_KEY") if current_env.get(key)]
    personal_keys_present = [key for key in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY") if current_env.get(key)]
    execution_allowed = bool(lab_keys_present) and not personal_keys_present
    return {
        "project_env_checked": project_env_checked,
        "project_env_loaded": project_env_loaded,
        "lab_api_key_present": bool(lab_keys_present),
        "lab_api_key_env_names": lab_keys_present,
        "personal_key_env_names_present": personal_keys_present,
        "execution_allowed": execution_allowed,
        "reason": _api_guard_reason(lab_keys_present, personal_keys_present),
    }


def _api_guard_reason(lab_keys_present: list[str], personal_keys_present: list[str]) -> str:
    if personal_keys_present:
        return "personal API key environment variables are present; refusing execution"
    if not lab_keys_present:
        return "no lab API key environment variable is present"
    return "lab API key present and no personal key env vars detected"


def _strict_sdk_gate(selected_by_plan: dict[int, list[dict[str, Any]]]) -> dict[str, Any]:
    selected_runs = [run for runs in selected_by_plan.values() for run in runs]
    non_strict_runs = [
        {
            "run_id": run.get("run_id"),
            "dataset_name": run.get("dataset_name"),
            "model": run.get("model"),
            "workflow_preset": run.get("workflow_preset"),
            "split": run.get("split"),
        }
        for run in selected_runs
        if not bool(run.get("strict_claude_sdk_nodes", False))
    ]
    return {
        "status": "pass" if not non_strict_runs else "fail",
        "execution_allowed": not non_strict_runs,
        "selected_run_count": len(selected_runs),
        "strict_run_count": len(selected_runs) - len(non_strict_runs),
        "non_strict_run_count": len(non_strict_runs),
        "non_strict_runs": non_strict_runs[:20],
        "reason": "all selected runs require strict Claude SDK nodes"
        if not non_strict_runs
        else "one or more selected runs allow legacy SDK fallback",
    }


def _command_binding_gate(selected_by_plan: dict[int, list[dict[str, Any]]]) -> dict[str, Any]:
    selected_runs = [run for runs in selected_by_plan.values() for run in runs]
    required_flags = (
        "--input-path",
        "--model",
        "--workflow-preset",
        "--split-manifest",
        "--split",
        "--claude-sdk-nodes",
        "--output-path",
        "--trajectory-dir",
        "--experiment-plan",
        "--experiment-run-id",
        "--strict-claude-sdk-nodes",
    )
    forbidden_flags = ("--allow-legacy-sdk-fallback", "--disable-public-validators")
    invalid_runs = []
    for run in selected_runs:
        command = [str(item) for item in run.get("command", []) or []]
        missing = [flag for flag in required_flags if flag not in command]
        forbidden = [flag for flag in forbidden_flags if flag in command]
        run_id = str(run.get("run_id") or "")
        experiment_run_id = _command_value(command, "--experiment-run-id")
        mismatches = []
        if run_id and experiment_run_id and experiment_run_id != run_id:
            mismatches.append(
                {
                    "field": "experiment_run_id",
                    "expected": run_id,
                    "actual": experiment_run_id,
                }
            )
        if missing or forbidden or mismatches:
            invalid_runs.append(
                {
                    "run_id": run.get("run_id"),
                    "dataset_name": run.get("dataset_name"),
                    "model": run.get("model"),
                    "workflow_preset": run.get("workflow_preset"),
                    "split": run.get("split"),
                    "missing_flags": missing,
                    "forbidden_flags": forbidden,
                    "mismatches": mismatches,
                }
            )
    return {
        "status": "pass" if not invalid_runs else "fail",
        "execution_allowed": not invalid_runs,
        "selected_run_count": len(selected_runs),
        "valid_command_count": len(selected_runs) - len(invalid_runs),
        "invalid_command_count": len(invalid_runs),
        "invalid_runs": invalid_runs[:20],
        "required_flags": list(required_flags),
        "forbidden_flags": list(forbidden_flags),
        "reason": "all selected run commands include required clean execution bindings"
        if not invalid_runs
        else "one or more selected run commands are missing clean execution bindings",
    }


def _command_value(command: list[str], flag: str) -> str | None:
    try:
        index = command.index(flag)
    except ValueError:
        return None
    if index + 1 >= len(command):
        return None
    return command[index + 1]


def _select_suite_batch(
    *,
    plan_contexts: list[dict[str, Any]],
    max_runs: int | None,
    batch_strategy: str,
) -> dict[int, list[dict[str, Any]]]:
    selected: dict[int, list[dict[str, Any]]] = {index: [] for index in range(len(plan_contexts))}
    if max_runs is None:
        for index, context in enumerate(plan_contexts):
            selected[index] = list(context["resume_runs"])
        return selected
    budget = max(0, max_runs)
    if batch_strategy == "sequential":
        for index, context in enumerate(plan_contexts):
            if budget <= 0:
                break
            runs = list(context["resume_runs"])[:budget]
            selected[index] = runs
            budget -= len(runs)
        return selected

    positions = [0 for _ in plan_contexts]
    while budget > 0:
        made_progress = False
        for index, context in enumerate(plan_contexts):
            runs = context["resume_runs"]
            if positions[index] >= len(runs):
                continue
            selected[index].append(runs[positions[index]])
            positions[index] += 1
            budget -= 1
            made_progress = True
            if budget <= 0:
                break
        if not made_progress:
            break
    return selected


def _select_pending_commands(
    *,
    pending_by_plan: list[list[dict[str, Any]]],
    max_pending_commands: int,
    batch_strategy: str,
) -> list[dict[str, Any]]:
    if max_pending_commands <= 0:
        return []
    if batch_strategy == "sequential":
        commands: list[dict[str, Any]] = []
        for plan_pending in pending_by_plan:
            for item in plan_pending:
                if len(commands) >= max_pending_commands:
                    return commands
                commands.append(item)
        return commands

    commands = []
    positions = [0 for _ in pending_by_plan]
    while len(commands) < max_pending_commands:
        made_progress = False
        for index, plan_pending in enumerate(pending_by_plan):
            if positions[index] >= len(plan_pending):
                continue
            commands.append(plan_pending[positions[index]])
            positions[index] += 1
            made_progress = True
            if len(commands) >= max_pending_commands:
                break
        if not made_progress:
            break
    return commands


def write_suite_status(status: dict[str, Any], output_format: str, output_path: str | Path | None = None) -> None:
    if output_format == "json":
        text = json.dumps(status, indent=2, ensure_ascii=False, default=str) + "\n"
    elif output_format == "markdown":
        text = _format_suite_status_markdown(status)
    else:
        raise ValueError(f"unsupported format: {output_format}")
    if output_path:
        path = Path(output_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    else:
        print(text, end="")


def build_suite_execution_manifest(
    *,
    suite_manifest_path: str | Path,
    batch_size: int = 10,
    batch_strategy: str = "balanced",
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    if batch_size <= 0:
        raise ValueError("batch_size must be positive")
    suite_path = Path(suite_manifest_path)
    status = build_suite_status(
        suite_manifest_path=suite_path,
        max_pending_commands=1_000_000,
        batch_strategy=batch_strategy,
        env=env,
    )
    pending = status.get("next_pending_commands", []) or []
    batches = []
    for offset in range(0, len(pending), batch_size):
        items = pending[offset : offset + batch_size]
        exact_run_commands = [
            {
                "run_id": item.get("run_id"),
                "dataset_name": item.get("dataset_name"),
                "command": item.get("command", []),
                "command_sha256": _json_sha256(item.get("command", [])),
            }
            for item in items
        ]
        suite_execute_command = [
            "python",
            "-m",
            "tableflows.processing.experiment_suite",
            "--run-suite",
            str(suite_path),
            "--execute",
            "--max-runs",
            str(len(items)),
            "--batch-strategy",
            batch_strategy,
        ]
        batches.append(
            {
                "batch_index": len(batches) + 1,
                "run_count": len(items),
                "run_ids": [item.get("run_id") for item in items],
                "run_ids_sha256": _json_sha256([item.get("run_id") for item in items]),
                "datasets": sorted({str(item.get("dataset_name")) for item in items if item.get("dataset_name")}),
                "suite_execute_command": suite_execute_command,
                "suite_execute_command_sha256": _json_sha256(suite_execute_command),
                "exact_run_commands": exact_run_commands,
                "exact_run_commands_sha256": _json_sha256(exact_run_commands),
            }
        )
    suite_dir = suite_path.parent
    return {
        "schema_version": "p6.suite_execution_manifest.v1",
        "suite_manifest_path": str(suite_path),
        "suite_manifest_sha256": _file_sha256(suite_path),
        "suite_name": status.get("suite_name"),
        "git_provenance": status.get("git_provenance", {}),
        "batch_size": batch_size,
        "batch_strategy": batch_strategy,
        "pending_run_count": len(pending),
        "batch_count": len(batches),
        "execution_readiness": status.get("execution_readiness", {}),
        "status_summary": status.get("summary", {}),
        "matrix_coverage": status.get("matrix_coverage", {}),
        "batches": batches,
        "refresh_commands": {
            "status_json": [
                "python",
                "-m",
                "tableflows.processing.experiment_suite",
                "--status-suite",
                str(suite_path),
                "--status-output",
                str(suite_dir / "suite_status.json"),
                "--max-pending-commands",
                str(batch_size),
                "--batch-strategy",
                batch_strategy,
            ],
            "status_markdown": [
                "python",
                "-m",
                "tableflows.processing.experiment_suite",
                "--status-suite",
                str(suite_path),
                "--status-format",
                "markdown",
                "--status-output",
                str(suite_dir / "suite_status.md"),
                "--max-pending-commands",
                str(batch_size),
                "--batch-strategy",
                batch_strategy,
            ],
        },
        "guardrails": {
            "manifest_only_no_model_calls": True,
            "requires_lab_api_for_execution": True,
            "refuses_personal_api_keys": True,
            "requires_source_guard_for_execution": True,
            "requires_strict_sdk_nodes_for_execution": True,
            "requires_artifact_secret_scan_for_execution": True,
            "requires_split_design_for_execution": True,
            "official_evaluator_score_drives_repair": False,
        },
    }


def write_suite_execution_manifest(manifest: dict[str, Any], output_path: str | Path) -> None:
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8")


def _suite_run_status(*, run_id: str, outcome_dir: Path, command: list[Any]) -> dict[str, Any]:
    if not str(outcome_dir):
        return {
            "run_id": run_id,
            "status": "error",
            "outcomes_dir": "",
            "run_summary_count": 0,
            "error": "missing expected outcomes dir",
            "command": command,
        }
    if not outcome_dir.exists():
        return {
            "run_id": run_id,
            "status": "pending",
            "outcomes_dir": str(outcome_dir),
            "run_summary_count": 0,
            "command": command,
        }
    summaries = sorted(outcome_dir.rglob("run_summary.json"))
    if not summaries:
        return {
            "run_id": run_id,
            "status": "empty",
            "outcomes_dir": str(outcome_dir),
            "run_summary_count": 0,
            "command": command,
        }
    return {
        "run_id": run_id,
        "status": "completed",
        "outcomes_dir": str(outcome_dir),
        "run_summary_count": len(summaries),
        "run_summary_paths": [str(path) for path in summaries[:5]],
        "command": command,
    }


def _format_suite_status_markdown(status: dict[str, Any]) -> str:
    summary = status.get("summary", {}) or {}
    matrix = status.get("matrix_coverage", {}) or {}
    readiness = status.get("execution_readiness", {}) or {}
    lines = [
        f"# {status.get('suite_name', 'Experiment Suite')} Status",
        "",
        f"Status: **{status.get('status')}**",
        f"Execution ready: **{readiness.get('execution_allowed', False)}**",
        "",
        "| Metric | Value |",
        "| --- | ---: |",
        f"| Runs | {summary.get('run_count', 0)} |",
        f"| Completed | {summary.get('completed_count', 0)} |",
        f"| Pending | {summary.get('pending_count', 0)} |",
        f"| Empty | {summary.get('empty_count', 0)} |",
        f"| Errors | {summary.get('error_count', 0)} |",
        f"| Matrix complete | {matrix.get('complete', False)} |",
        f"| Matrix missing cells | {matrix.get('missing_cell_count', 0)} |",
        "",
        "| Gate | Status | Reason |",
        "| --- | --- | --- |",
        "| API | {status} | {reason} |".format(
            status=(readiness.get("api_guard", {}) or {}).get("execution_allowed", False),
            reason=(readiness.get("api_guard", {}) or {}).get("reason", ""),
        ),
        "| Source guard | {status} | {reason} |".format(
            status=(readiness.get("source_guard", {}) or {}).get("status", ""),
            reason=(readiness.get("source_guard", {}) or {}).get("reason", ""),
        ),
        "| Strict SDK | {status} | {reason} |".format(
            status=(readiness.get("strict_sdk_gate", {}) or {}).get("status", ""),
            reason=(readiness.get("strict_sdk_gate", {}) or {}).get("reason", ""),
        ),
        "| Command bindings | {status} | {reason} |".format(
            status=(readiness.get("command_binding_gate", {}) or {}).get("status", ""),
            reason=(readiness.get("command_binding_gate", {}) or {}).get("reason", ""),
        ),
        "| Artifact secret scan | {status} | {reason} |".format(
            status=(readiness.get("artifact_secret_scan", {}) or {}).get("status", ""),
            reason=(readiness.get("artifact_secret_scan", {}) or {}).get("reason", ""),
        ),
        "| Split design | {status} | {reason} |".format(
            status=(readiness.get("split_design", {}) or {}).get("status", ""),
            reason=(readiness.get("split_design", {}) or {}).get("reason", ""),
        ),
        "",
        "| Dataset | Runs | Completed | Pending | Empty | Errors |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for plan in status.get("plans", []) or []:
        lines.append(
            "| {dataset} | {runs} | {completed} | {pending} | {empty} | {errors} |".format(
                dataset=plan.get("dataset_name", ""),
                runs=plan.get("run_count", 0),
                completed=plan.get("completed_count", 0),
                pending=plan.get("pending_count", 0),
                empty=plan.get("empty_count", 0),
                errors=plan.get("error_count", 0),
            )
        )
    pending = status.get("next_pending_commands", []) or []
    if pending:
        lines.extend(["", "## Next Pending Commands", ""])
        for item in pending:
            command = " ".join(str(part) for part in item.get("command", []) or [])
            lines.extend([f"### {item.get('run_id')}", "", "```powershell", command, "```", ""])
    return "\n".join(lines).rstrip() + "\n"


def _slug(value: str) -> str:
    return "".join(ch.lower() if ch.isalnum() else "_" for ch in str(value)).strip("_")


def _matches_suite_dataset(required: str, actual: str) -> bool:
    aliases = _suite_dataset_aliases(required)
    return _slug(actual) in aliases


def _suite_dataset_aliases(name: str) -> set[str]:
    normalized = _slug(name)
    aliases = {normalized}
    if normalized == "ritbench":
        aliases.update({"ritbench_sample", "rit_bench", "rit_bench_sample"})
    if normalized == "spreadsheetbench":
        aliases.update(
            {
                "spreadsheetbench_verified",
                "spreadsheetbench_verified_400",
                "spreadsheetbench_verified_400_public",
                "spreadsheet_bench",
            }
        )
    return aliases


def _infer_outcomes_root(plan_record: dict[str, Any]) -> str:
    dirs = plan_record.get("expected_outcomes_dirs", []) or []
    if not dirs:
        return "outcomes"
    return str(Path(str(dirs[0])).parent)


def _infer_suite_outcomes_root(suite: dict[str, Any]) -> str:
    for plan_record in suite.get("plans", []) or []:
        return _infer_outcomes_root(plan_record)
    return "outcomes"


def _file_sha256(path: str | Path) -> str | None:
    item = Path(path)
    if not item.is_file():
        return None
    digest = hashlib.sha256()
    with item.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _git_provenance() -> dict[str, Any]:
    def run_git(args: list[str]) -> str | None:
        try:
            result = subprocess.run(
                ["git", *args],
                cwd=Path.cwd(),
                capture_output=True,
                text=True,
                check=False,
            )
        except Exception:
            return None
        if result.returncode != 0:
            return None
        return result.stdout

    commit = (run_git(["rev-parse", "HEAD"]) or "").strip() or None
    status = run_git(["status", "--porcelain"])
    status_text = status if status is not None else None
    return {
        "commit": commit,
        "dirty": bool(status_text.strip()) if status_text is not None else None,
        "status_porcelain_sha256": hashlib.sha256(status_text.encode("utf-8")).hexdigest()
        if status_text is not None
        else None,
    }


def _json_sha256(value: Any) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build a multi-dataset offline experiment suite bundle.")
    parser.add_argument("--suite-name")
    parser.add_argument("--plan", nargs="+")
    parser.add_argument("--output-dir")
    parser.add_argument("--inventory", nargs="*", default=[])
    parser.add_argument("--source-guard", nargs="*", default=[])
    parser.add_argument("--required-dataset", action="append", default=[])
    parser.add_argument("--required-model", action="append", default=[])
    parser.add_argument("--outcomes-root", default="outcomes")
    parser.add_argument("--preset")
    parser.add_argument("--split", choices=["train", "inner_validation", "outer_holdout"])
    parser.add_argument("--model")
    parser.add_argument("--limit-per-plan", type=int)
    parser.add_argument("--run-suite", help="Existing suite_manifest.json to preflight or execute.")
    parser.add_argument("--status-suite", help="Existing suite_manifest.json to scan for completed/pending runs.")
    parser.add_argument("--execution-manifest-suite", help="Existing suite_manifest.json to convert into execution batches.")
    parser.add_argument("--execute", action="store_true", help="Execute an existing suite after API guard passes.")
    parser.add_argument("--rerun-completed", action="store_true", help="Re-run suite runs that already have run_summary.json.")
    parser.add_argument("--max-runs", type=int, help="Maximum number of pending suite runs to preflight or execute this invocation.")
    parser.add_argument("--batch-strategy", choices=["sequential", "balanced"], default="sequential")
    parser.add_argument("--status-format", choices=["json", "markdown"], default="json")
    parser.add_argument("--status-output")
    parser.add_argument("--max-pending-commands", type=int, default=20)
    parser.add_argument("--execution-manifest-output")
    parser.add_argument("--execution-batch-size", type=int, default=10)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.run_suite:
        report = run_experiment_suite(
            suite_manifest_path=args.run_suite,
            execute=args.execute,
            rerun_completed=args.rerun_completed,
            max_runs=args.max_runs,
            batch_strategy=args.batch_strategy,
        )
        print(json.dumps(report, indent=2, ensure_ascii=False, default=str))
        return 0 if not args.execute or report.get("execution_allowed") else 2
    if args.status_suite:
        status = build_suite_status(
            suite_manifest_path=args.status_suite,
            max_pending_commands=args.max_pending_commands,
            batch_strategy=args.batch_strategy,
        )
        write_suite_status(status, args.status_format, args.status_output)
        return 0
    if args.execution_manifest_suite:
        output = args.execution_manifest_output or str(
            Path(args.execution_manifest_suite).parent / "suite_execution_manifest.json"
        )
        manifest = build_suite_execution_manifest(
            suite_manifest_path=args.execution_manifest_suite,
            batch_size=args.execution_batch_size,
            batch_strategy=args.batch_strategy,
        )
        write_suite_execution_manifest(manifest, output)
        print(json.dumps(manifest, indent=2, ensure_ascii=False, default=str))
        return 0
    missing = [
        name
        for name, value in {
            "--suite-name": args.suite_name,
            "--plan": args.plan,
            "--output-dir": args.output_dir,
        }.items()
        if not value
    ]
    if missing:
        raise SystemExit(f"missing required arguments for build mode: {', '.join(missing)}")
    suite = build_experiment_suite(
        suite_name=args.suite_name,
        plan_paths=args.plan,
        output_dir=args.output_dir,
        inventory_paths=args.inventory,
        source_guard_paths=args.source_guard,
        required_datasets=args.required_dataset or None,
        required_models=args.required_model or None,
        outcomes_root=args.outcomes_root,
        preset=args.preset,
        split=args.split,
        model=args.model,
        limit_per_plan=args.limit_per_plan,
    )
    print(json.dumps(suite, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
