from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, TextIO


REQUIRED_ABLATION_PRESETS = (
    "agent_only",
    "agent_grounding",
    "agent_grounding_plan",
    "agent_grounding_validators",
    "trusted_full",
)


def build_completion_audit(
    *,
    final_report_paths: list[str | Path] | None = None,
    checkpoint_paths: list[str | Path] | None = None,
    inventory_paths: list[str | Path] | None = None,
    source_guard_paths: list[str | Path] | None = None,
    secret_scan_paths: list[str | Path] | None = None,
    split_design_paths: list[str | Path] | None = None,
    workflow_search_paths: list[str | Path] | None = None,
    suite_manifest_paths: list[str | Path] | None = None,
    execution_manifest_paths: list[str | Path] | None = None,
    required_datasets: list[str] | None = None,
    required_models: list[str] | None = None,
) -> dict[str, Any]:
    final_reports = [_load_json_record(path) for path in final_report_paths or []]
    checkpoints = [_load_json_record(path) for path in checkpoint_paths or []]
    inventories = [_load_json_record(path) for path in inventory_paths or []]
    source_guards = [_load_json_record(path) for path in source_guard_paths or []]
    secret_scans = [_load_json_record(path) for path in secret_scan_paths or []]
    split_designs = [_load_json_record(path) for path in split_design_paths or []]
    workflow_searches = [_load_json_record(path) for path in workflow_search_paths or []]
    suite_manifests = [_load_json_record(path) for path in suite_manifest_paths or []]
    execution_manifests = [_load_json_record(path) for path in execution_manifest_paths or []]

    result_rows = _collect_result_rows(final_reports)
    invalid_rows = _collect_invalid_result_rows(final_reports)
    datasets_with_results = sorted({str(row.get("dataset_name")) for row in result_rows if row.get("dataset_name")})
    inventoried_datasets = _inventoried_datasets(inventories)
    required = required_datasets or ["RITBench", "SpreadsheetBench"]
    models = required_models or []

    guardrails = _merged_guardrails(final_reports, checkpoints, inventories)
    requirements = _requirements(
        final_reports=final_reports,
        result_rows=result_rows,
        datasets_with_results=datasets_with_results,
        inventoried_datasets=inventoried_datasets,
        inventories=inventories,
        required_datasets=required,
        required_models=models,
        guardrails=guardrails,
        checkpoints=checkpoints,
        source_guards=source_guards,
        secret_scans=secret_scans,
        split_designs=split_designs,
        workflow_searches=workflow_searches,
        suite_manifests=suite_manifests,
        execution_manifests=execution_manifests,
    )
    status = "ready" if all(item["status"] == "pass" for item in requirements) else "incomplete"

    return {
        "schema_version": "p6.completion_audit.v1",
        "status": status,
        "summary": {
            "result_row_count": len(result_rows),
            "invalid_result_row_count": len(invalid_rows),
            "datasets_with_results": datasets_with_results,
            "inventoried_datasets": sorted(inventoried_datasets),
            "required_datasets": required,
            "required_models": models,
            "pass_count": sum(1 for item in requirements if item["status"] == "pass"),
            "infra_ready_count": sum(1 for item in requirements if item["status"] == "infra_ready"),
            "incomplete_count": sum(1 for item in requirements if item["status"] == "incomplete"),
            "fail_count": sum(1 for item in requirements if item["status"] == "fail"),
        },
        "guardrails": guardrails,
        "requirements": requirements,
        "next_required_actions": _next_required_actions(requirements),
        "evidence": {
            "final_reports": _compact_records(final_reports),
            "checkpoints": _compact_records(checkpoints),
            "inventories": _compact_records(inventories),
            "source_guards": _compact_records(source_guards),
            "secret_scans": _compact_records(secret_scans),
            "split_designs": _compact_records(split_designs),
            "workflow_searches": _compact_records(workflow_searches),
            "suite_manifests": _compact_records(suite_manifests),
            "execution_manifests": _compact_records(execution_manifests),
            "invalid_result_rows": invalid_rows[:20],
        },
    }


def _requirements(
    *,
    final_reports: list[dict[str, Any]],
    result_rows: list[dict[str, Any]],
    datasets_with_results: list[str],
    inventoried_datasets: set[str],
    inventories: list[dict[str, Any]],
    required_datasets: list[str],
    required_models: list[str],
    guardrails: dict[str, Any],
    checkpoints: list[dict[str, Any]],
    source_guards: list[dict[str, Any]],
    secret_scans: list[dict[str, Any]],
    split_designs: list[dict[str, Any]],
    workflow_searches: list[dict[str, Any]],
    suite_manifests: list[dict[str, Any]],
    execution_manifests: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    requirements = []
    requirements.append(
        _requirement(
            "clean_guardrails",
            "No hidden fallback, no evaluator-driven repair, strict SDK execution guardrails",
            _clean_guardrail_status(guardrails, source_guards, secret_scans),
            {
                "strict_sdk_nodes_default": guardrails["strict_sdk_nodes_default"],
                "requires_lab_api_for_execution": guardrails["requires_lab_api_for_execution"],
                "model_calls_performed": guardrails["model_calls_performed"],
                "official_evaluator_score_drives_repair": guardrails["official_evaluator_score_drives_repair"],
                "contains_hidden_or_evaluator_feedback": guardrails["contains_hidden_or_evaluator_feedback"],
                "reads_eval_or_answer_files": guardrails["reads_eval_or_answer_files"],
                "source_guard": _source_guard_evidence(source_guards),
                "secret_scan": _secret_scan_evidence(secret_scans),
            },
        )
    )
    requirements.append(
        _requirement(
            "artifact_secret_scan",
            "Experiment artifacts have been scanned for leaked secret values",
            _secret_scan_status(secret_scans),
            _secret_scan_evidence(secret_scans),
        )
    )
    requirements.append(
        _requirement(
            "real_result_rows",
            "At least one real benchmark outcome row is available",
            "pass" if result_rows else "incomplete",
            {"result_row_count": len(result_rows)},
        )
    )
    requirements.extend(
        _dataset_requirements(
            required_datasets=required_datasets,
            datasets_with_results=datasets_with_results,
            inventoried_datasets=inventoried_datasets,
        )
    )
    requirements.append(
        _requirement(
            "external_holdout_inventory",
            "At least one non-benchmark external holdout candidate is inventoried for generalization checks",
            _external_holdout_inventory_status(inventories),
            _external_holdout_inventory_evidence(inventories),
        )
    )
    requirements.append(
        _requirement(
            "split_design",
            "Public train/inner-validation/outer-holdout and CV fold design is auditable",
            _split_design_status(split_designs),
            _split_design_evidence(split_designs),
        )
    )
    requirements.append(
        _requirement(
            "workflow_search_holdout_isolation",
            "Workflow selection uses train/inner-validation only and keeps outer holdout for final evaluation",
            _workflow_search_status(workflow_searches),
            _workflow_search_evidence(workflow_searches),
        )
    )
    requirements.append(
        _requirement(
            "public_validator_catalog",
            "Public validator checks declare public contract refs, failure codes, and generalization boundaries",
            _validator_catalog_status(final_reports),
            _validator_catalog_evidence(final_reports),
        )
    )
    requirements.append(
        _requirement(
            "operator_error_rule_catalog",
            "Operator skills and error rules declare public sources, capabilities, failure codes, and boundaries",
            _operator_error_catalog_status(final_reports),
            _operator_error_catalog_evidence(final_reports),
        )
    )
    if required_models:
        requirements.append(
            _requirement(
                "planned_experiment_matrix",
                "Planned suite manifests cover required dataset/model/split cells before execution",
                _planned_matrix_status(suite_manifests, required_datasets, required_models),
                _planned_matrix_coverage(suite_manifests, required_datasets, required_models),
            )
        )
        requirements.append(
            _requirement(
                "planned_execution_batches",
                "Execution manifests batch pending planned runs without performing model calls",
                _execution_manifest_status(execution_manifests),
                _execution_manifest_evidence(execution_manifests),
            )
        )
        requirements.append(
            _requirement(
                "model_coverage",
                "Required base models have outcome rows",
                "pass" if _has_required_model_coverage(result_rows, required_models) else "incomplete",
                _model_coverage(result_rows, required_models),
            )
        )
        requirements.append(
            _requirement(
                "experiment_matrix_coverage",
                "Required dataset/model/split combinations have the full preset ladder",
                "pass"
                if _has_experiment_matrix_coverage(result_rows, required_datasets, required_models)
                else "incomplete",
                _experiment_matrix_coverage(result_rows, required_datasets, required_models),
            )
        )
    requirements.append(
        _requirement(
            "cross_validation_holdout",
            "Train, inner-validation, outer-holdout split evidence is present and has outcomes",
            "pass" if _has_dataset_split_outcomes(result_rows, required_datasets) else "incomplete",
            {
                "dataset_split_coverage": _dataset_split_coverage(result_rows, required_datasets),
                "split_manifests_present": _split_manifests_present(checkpoints),
            },
        )
    )
    requirements.append(
        _requirement(
            "agent_attribution",
            "Agent-only and full trusted system metrics can be separated",
            "pass" if _has_clean_comparable_agent_presets(result_rows, required_datasets) else "incomplete",
            {
                "comparable_groups": _comparable_agent_preset_groups(result_rows, required_datasets),
                "clean_agent_gate": _agent_row_gate(result_rows),
            },
        )
    )
    requirements.append(
        _requirement(
            "ablation_preset_coverage",
            "Full ablation preset ladder is present for each comparable dataset/model/split/fold group",
            "pass" if _has_full_ablation_preset_coverage(result_rows, required_datasets) else "incomplete",
            {
                "required_presets": list(REQUIRED_ABLATION_PRESETS),
                "groups": _ablation_preset_coverage_groups(result_rows, required_datasets),
            },
        )
    )
    requirements.append(
        _requirement(
            "contribution_attribution",
            "SDK, grounding, PlanIR, validator, and operator contributions are reportable",
            "pass" if _rows_have_contribution_attribution(result_rows) else "incomplete",
            _contribution_attribution_gate(result_rows),
        )
    )
    requirements.append(
        _requirement(
            "accuracy_cost_time",
            "Raw/trusted accuracy, cost, and time are reportable from outcomes",
            "pass" if _rows_have_metrics(result_rows) else "incomplete",
            {"checked_fields": ["trusted_accuracy", "task_count", "avg_sdk_cost_usd", "avg_execution_time_sec"]},
        )
    )
    requirements.append(
        _requirement(
            "artifact_and_trajectory_audit",
            "Run summaries can carry artifact hashes, trajectories, and public failure taxonomy",
            "infra_ready"
            if not result_rows
            else "pass"
            if _rows_have_reproducibility_coverage(result_rows)
            else "incomplete",
            _reproducibility_coverage_gate(result_rows),
        )
    )
    return requirements


def _dataset_requirements(
    *,
    required_datasets: list[str],
    datasets_with_results: list[str],
    inventoried_datasets: set[str],
) -> list[dict[str, Any]]:
    items = []
    for required in required_datasets:
        has_result = _matches_dataset(required, datasets_with_results)
        has_inventory = _matches_dataset(required, inventoried_datasets)
        status = "pass" if has_result else "infra_ready" if has_inventory else "incomplete"
        items.append(
            _requirement(
                f"dataset_{_slug(required)}",
                f"{required} has discoverable data and benchmark outcomes",
                status,
                {
                    "matched_inventory": sorted(name for name in inventoried_datasets if _matches_dataset(required, [name])),
                    "matched_results": sorted(name for name in datasets_with_results if _matches_dataset(required, [name])),
                },
            )
        )
    return items


def _requirement(name: str, description: str, status: str, evidence: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": name,
        "description": description,
        "status": status,
        "evidence": evidence,
    }


def _collect_result_rows(final_reports: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows = []
    for record in final_reports:
        data = record.get("json", {}) or {}
        rows.extend(
            row
            for row in data.get("rows", []) or []
            if isinstance(row, dict) and _as_int(row.get("task_count"), 0) > 0
        )
    return rows


def _collect_invalid_result_rows(final_reports: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows = []
    for record in final_reports:
        data = record.get("json", {}) or {}
        for row in data.get("rows", []) or []:
            if isinstance(row, dict) and _as_int(row.get("task_count"), 0) <= 0:
                rows.append(
                    {
                        "source_report": record.get("path"),
                        "dataset_name": row.get("dataset_name"),
                        "model": row.get("model"),
                        "workflow_preset": row.get("workflow_preset"),
                        "split": row.get("split"),
                        "task_count": row.get("task_count"),
                    }
                )
    return rows


def _inventoried_datasets(inventories: list[dict[str, Any]]) -> set[str]:
    names = set()
    for record in inventories:
        data = record.get("json", {}) or {}
        for item in data.get("datasets", []) or []:
            if item.get("valid_processing_dataset") and item.get("dataset_name"):
                names.add(str(item["dataset_name"]))
    return names


def _external_holdout_inventory_status(inventories: list[dict[str, Any]]) -> str:
    evidence = _external_holdout_inventory_evidence(inventories)
    if evidence["load_error_count"]:
        return "fail"
    if evidence["external_holdout_ready_count"] > 0:
        return "pass"
    return "incomplete"


def _external_holdout_inventory_evidence(inventories: list[dict[str, Any]]) -> dict[str, Any]:
    records = []
    for record in inventories:
        data = record.get("json", {}) or {}
        for item in data.get("datasets", []) or []:
            if not isinstance(item, dict) or not item.get("valid_processing_dataset"):
                continue
            role = str(item.get("dataset_role") or "")
            if not role:
                dataset_name = str(item.get("dataset_name") or "")
                role = (
                    "known_benchmark"
                    if _matches_dataset("RITBench", [dataset_name])
                    or _matches_dataset("SpreadsheetBench", [dataset_name])
                    else "external_holdout_candidate"
                )
            records.append(
                {
                    "inventory_path": record.get("path"),
                    "dataset_name": item.get("dataset_name"),
                    "dataset_role": role,
                    "task_count": item.get("task_count", 0),
                    "can_generate_split_manifest": bool(item.get("can_generate_split_manifest", False)),
                    "external_holdout_candidate": role == "external_holdout_candidate",
                    "external_holdout_ready": bool(item.get("external_holdout_ready", False)),
                    "split_preview_ready": bool(item.get("split_preview_ready", False)),
                    "forbidden_artifact_count": item.get("forbidden_artifact_count", 0),
                }
            )
    external = [item for item in records if item.get("external_holdout_candidate")]
    ready = [item for item in external if item.get("external_holdout_ready")]
    return {
        "inventory_count": len(inventories),
        "load_error_count": sum(int(bool(record.get("load_error"))) for record in inventories),
        "valid_dataset_count": len(records),
        "known_benchmark_dataset_count": sum(int(item.get("dataset_role") == "known_benchmark") for item in records),
        "external_holdout_candidate_count": len(external),
        "external_holdout_ready_count": len(ready),
        "external_holdout_candidates": external[:20],
        "external_holdout_ready": ready[:20],
        "records": records[:50],
    }


def _merged_guardrails(
    final_reports: list[dict[str, Any]],
    checkpoints: list[dict[str, Any]],
    inventories: list[dict[str, Any]],
) -> dict[str, Any]:
    records = [*final_reports, *checkpoints, *inventories]
    lab_values = _guard_values(records, "requires_lab_api_for_execution")
    strict_values = _guard_values(records, "strict_sdk_nodes_default")
    return {
        "model_calls_performed": any(_guard(record, "model_calls_performed") for record in records),
        "requires_lab_api_for_execution": bool(lab_values) and all(lab_values),
        "requires_lab_api_for_execution_explicit_values": lab_values,
        "strict_sdk_nodes_default": bool(strict_values) and all(strict_values),
        "strict_sdk_nodes_default_explicit_values": strict_values,
        "official_evaluator_score_drives_repair": any(
            _guard(record, "official_evaluator_score_drives_repair") for record in records
        ),
        "contains_hidden_or_evaluator_feedback": any(
            _guard(record, "contains_hidden_or_evaluator_feedback")
            or _guard(record, "reads_hidden_or_evaluator_feedback")
            for record in records
        ),
        "reads_eval_or_answer_files": any(_guard(record, "reads_eval_or_answer_files") for record in records),
    }


def _clean_guardrail_status(
    guardrails: dict[str, Any],
    source_guards: list[dict[str, Any]] | None = None,
    secret_scans: list[dict[str, Any]] | None = None,
) -> str:
    if (
        guardrails["official_evaluator_score_drives_repair"]
        or guardrails["contains_hidden_or_evaluator_feedback"]
        or guardrails["reads_eval_or_answer_files"]
    ):
        return "fail"
    if _source_guard_status(source_guards or []) == "fail":
        return "fail"
    if _secret_scan_status(secret_scans or []) == "fail":
        return "fail"
    if _source_guard_status(source_guards or []) != "pass":
        return "incomplete"
    if not guardrails["strict_sdk_nodes_default"] or not guardrails["requires_lab_api_for_execution"]:
        return "incomplete"
    return "pass"


def _source_guard_status(source_guards: list[dict[str, Any]]) -> str:
    if not source_guards:
        return "missing"
    if any(((record.get("json", {}) or {}).get("status") == "fail") for record in source_guards):
        return "fail"
    if all(((record.get("json", {}) or {}).get("status") == "pass") for record in source_guards):
        return "pass"
    return "incomplete"


def _source_guard_evidence(source_guards: list[dict[str, Any]]) -> dict[str, Any]:
    status = _source_guard_status(source_guards)
    failing_checks = []
    for record in source_guards:
        data = record.get("json", {}) or {}
        for check in data.get("checks", []) or []:
            if isinstance(check, dict) and check.get("status") == "fail":
                failing_checks.append(
                    {
                        "source_guard": record.get("path"),
                        "name": check.get("name"),
                        "evidence": check.get("evidence", {}),
                    }
                )
    return {
        "status": status,
        "report_count": len(source_guards),
        "failing_checks": failing_checks[:20],
    }


def _secret_scan_status(secret_scans: list[dict[str, Any]]) -> str:
    if not secret_scans:
        return "incomplete"
    if any(record.get("load_error") for record in secret_scans):
        return "fail"
    if any(((record.get("json", {}) or {}).get("status") == "fail") for record in secret_scans):
        return "fail"
    if all(((record.get("json", {}) or {}).get("status") == "pass") for record in secret_scans):
        return "pass"
    return "incomplete"


def _secret_scan_evidence(secret_scans: list[dict[str, Any]]) -> dict[str, Any]:
    failing_findings = []
    for record in secret_scans:
        data = record.get("json", {}) or {}
        for finding in data.get("findings", []) or []:
            failing_findings.append(
                {
                    "artifact_secret_scan": record.get("path"),
                    "path": finding.get("path"),
                    "line": finding.get("line"),
                    "pattern": finding.get("pattern"),
                    "preview": finding.get("preview"),
                }
            )
    return {
        "status": _secret_scan_status(secret_scans),
        "report_count": len(secret_scans),
        "finding_count": sum(
            _as_int(((record.get("json", {}) or {}).get("summary", {}) or {}).get("finding_count"), 0)
            for record in secret_scans
        ),
        "failing_findings": failing_findings[:20],
    }


def _split_design_status(split_designs: list[dict[str, Any]]) -> str:
    if not split_designs:
        return "incomplete"
    if any(record.get("load_error") for record in split_designs):
        return "fail"
    if any(((record.get("json", {}) or {}).get("status") == "fail") for record in split_designs):
        return "fail"
    if all(((record.get("json", {}) or {}).get("status") == "pass") for record in split_designs):
        return "pass"
    return "incomplete"


def _split_design_evidence(split_designs: list[dict[str, Any]]) -> dict[str, Any]:
    failing_checks = []
    records = []
    for record in split_designs:
        data = record.get("json", {}) or {}
        for manifest in data.get("manifests", []) or []:
            records.append(
                {
                    "split_design_audit": record.get("path"),
                    "dataset_name": manifest.get("dataset_name"),
                    "task_count": manifest.get("task_count"),
                    "split_counts": manifest.get("split_counts", {}),
                    "fold_count": manifest.get("fold_count"),
                    "status": manifest.get("status"),
                }
            )
            for check in manifest.get("checks", []) or []:
                if isinstance(check, dict) and check.get("status") == "fail":
                    failing_checks.append(
                        {
                            "split_design_audit": record.get("path"),
                            "dataset_name": manifest.get("dataset_name"),
                            "name": check.get("name"),
                        }
                    )
    return {
        "status": _split_design_status(split_designs),
        "report_count": len(split_designs),
        "manifest_count": sum(
            _as_int(((record.get("json", {}) or {}).get("summary", {}) or {}).get("manifest_count"), 0)
            for record in split_designs
        ),
        "records": records,
        "failing_checks": failing_checks[:20],
    }


def _guard(record: dict[str, Any], key: str) -> bool:
    return bool(((record.get("json", {}) or {}).get("guardrails", {}) or {}).get(key, False))


def _guard_values(records: list[dict[str, Any]], key: str) -> list[bool]:
    values = []
    for record in records:
        guardrails = ((record.get("json", {}) or {}).get("guardrails", {}) or {})
        if key in guardrails:
            values.append(bool(guardrails.get(key)))
    return values


def _has_dataset_split_outcomes(rows: list[dict[str, Any]], required_datasets: list[str]) -> bool:
    coverage = _dataset_split_coverage(rows, required_datasets)
    required_splits = {"train", "inner_validation", "outer_holdout"}
    return bool(coverage) and all(required_splits.issubset(set(item["splits"])) for item in coverage.values())


def _dataset_split_coverage(rows: list[dict[str, Any]], required_datasets: list[str]) -> dict[str, dict[str, Any]]:
    coverage = {}
    for required in required_datasets:
        matched = [row for row in rows if _matches_dataset(required, [str(row.get("dataset_name") or "")])]
        coverage[required] = {
            "datasets": sorted({str(row.get("dataset_name")) for row in matched if row.get("dataset_name")}),
            "splits": sorted({str(row.get("split")) for row in matched if row.get("split")}),
            "task_count": sum(_as_int(row.get("task_count"), 0) for row in matched),
        }
    return coverage


def _split_manifests_present(checkpoints: list[dict[str, Any]]) -> bool:
    for record in checkpoints:
        split = (record.get("json", {}) or {}).get("split_manifest", {}) or {}
        if split.get("exists") and split.get("split_counts"):
            return True
    return False


def _workflow_search_status(workflow_searches: list[dict[str, Any]]) -> str:
    evidence = _workflow_search_evidence(workflow_searches)
    if evidence["load_error_count"]:
        return "fail"
    if evidence["holdout_leak_count"]:
        return "fail"
    if evidence["ready_search_count"]:
        return "pass"
    if evidence["infra_ready_search_count"]:
        return "infra_ready"
    return "incomplete"


def _workflow_search_evidence(workflow_searches: list[dict[str, Any]]) -> dict[str, Any]:
    records = []
    for record in workflow_searches:
        report = record.get("json", {}) or {}
        policy = report.get("selection_policy", {}) or {}
        summary = report.get("summary", {}) or {}
        guardrails = report.get("guardrails", {}) or {}
        records.append(
            {
                "path": record.get("path"),
                "exists": record.get("exists"),
                "load_error": record.get("load_error"),
                "status": report.get("status"),
                "selection_splits": policy.get("selection_splits", []),
                "holdout_split": policy.get("holdout_split"),
                "holdout_used_for_selection": bool(
                    policy.get("holdout_used_for_selection")
                    or guardrails.get("holdout_used_for_selection")
                ),
                "selection_count": summary.get("selection_count", 0),
                "holdout_evaluation_count": summary.get("holdout_evaluation_count", 0),
            }
        )
    return {
        "report_count": len(records),
        "load_error_count": sum(int(bool(record.get("load_error"))) for record in records),
        "ready_search_count": sum(int(record.get("status") == "ready") for record in records),
        "infra_ready_search_count": sum(
            int(record.get("status") in {"no_results", "incomplete"})
            for record in records
        ),
        "holdout_leak_count": sum(int(bool(record.get("holdout_used_for_selection"))) for record in records),
        "records": records,
    }


def _validator_catalog_status(final_reports: list[dict[str, Any]]) -> str:
    evidence = _validator_catalog_evidence(final_reports)
    if evidence["load_error_count"]:
        return "fail"
    if evidence["catalog_count"] <= 0:
        return "incomplete"
    if evidence["non_public_catalog_count"] > 0 or evidence["empty_failure_code_catalog_count"] > 0:
        return "fail"
    return "pass"


def _validator_catalog_evidence(final_reports: list[dict[str, Any]]) -> dict[str, Any]:
    records = []
    for record in final_reports:
        catalog = (record.get("json", {}) or {}).get("public_validator_catalog", {})
        if not isinstance(catalog, dict) or not catalog:
            records.append(
                {
                    "path": record.get("path"),
                    "exists": bool(record.get("exists")),
                    "load_error": record.get("load_error"),
                    "catalog_present": False,
                }
            )
            continue
        records.append(
            {
                "path": record.get("path"),
                "exists": bool(record.get("exists")),
                "load_error": record.get("load_error"),
                "catalog_present": True,
                "schema_version": catalog.get("schema_version"),
                "validator_count": _as_int(catalog.get("validator_count"), 0),
                "failure_code_count": _as_int(catalog.get("failure_code_count"), 0),
                "all_public_contract_only": bool(catalog.get("all_public_contract_only", False)),
            }
        )
    return {
        "report_count": len(records),
        "load_error_count": sum(int(bool(record.get("load_error"))) for record in records),
        "catalog_count": sum(int(bool(record.get("catalog_present"))) for record in records),
        "non_public_catalog_count": sum(
            int(record.get("catalog_present") and not record.get("all_public_contract_only"))
            for record in records
        ),
        "empty_failure_code_catalog_count": sum(
            int(record.get("catalog_present") and _as_int(record.get("failure_code_count"), 0) <= 0)
            for record in records
        ),
        "records": records,
    }


def _operator_error_catalog_status(final_reports: list[dict[str, Any]]) -> str:
    evidence = _operator_error_catalog_evidence(final_reports)
    if evidence["load_error_count"]:
        return "fail"
    if evidence["catalog_count"] <= 0:
        return "incomplete"
    if evidence["non_public_catalog_count"] > 0 or evidence["empty_catalog_count"] > 0:
        return "fail"
    return "pass"


def _operator_error_catalog_evidence(final_reports: list[dict[str, Any]]) -> dict[str, Any]:
    records = []
    for record in final_reports:
        catalog = (record.get("json", {}) or {}).get("operator_error_rule_catalog", {})
        operator_catalog = catalog.get("operator_skills", {}) if isinstance(catalog, dict) else {}
        error_catalog = catalog.get("error_rules", {}) if isinstance(catalog, dict) else {}
        catalog_present = bool(operator_catalog or error_catalog)
        operator_public = bool(operator_catalog.get("all_public_contract_only", False))
        error_public = bool(error_catalog.get("all_public_contract_only", False))
        records.append(
            {
                "path": record.get("path"),
                "exists": bool(record.get("exists")),
                "load_error": record.get("load_error"),
                "catalog_present": catalog_present,
                "operator_skill_count": _as_int(operator_catalog.get("skill_count"), 0),
                "error_rule_count": _as_int(error_catalog.get("rule_count"), 0),
                "operator_failure_code_count": _as_int(operator_catalog.get("failure_code_count"), 0),
                "error_rule_failure_code_count": _as_int(error_catalog.get("failure_code_count"), 0),
                "all_public_contract_only": operator_public and error_public,
            }
        )
    return {
        "report_count": len(records),
        "load_error_count": sum(int(bool(record.get("load_error"))) for record in records),
        "catalog_count": sum(int(bool(record.get("catalog_present"))) for record in records),
        "non_public_catalog_count": sum(
            int(record.get("catalog_present") and not record.get("all_public_contract_only"))
            for record in records
        ),
        "empty_catalog_count": sum(
            int(
                record.get("catalog_present")
                and (
                    _as_int(record.get("operator_skill_count"), 0) <= 0
                    or _as_int(record.get("error_rule_count"), 0) <= 0
                    or _as_int(record.get("operator_failure_code_count"), 0) <= 0
                    or _as_int(record.get("error_rule_failure_code_count"), 0) <= 0
                )
            )
            for record in records
        ),
        "records": records,
    }


def _has_required_model_coverage(rows: list[dict[str, Any]], required_models: list[str]) -> bool:
    coverage = _model_coverage(rows, required_models)
    return bool(rows) and not coverage["missing_models"]


def _model_coverage(rows: list[dict[str, Any]], required_models: list[str]) -> dict[str, Any]:
    present = sorted({str(row.get("model")) for row in rows if row.get("model")})
    required = [str(model) for model in required_models]
    return {
        "required_models": required,
        "present_models": present,
        "missing_models": [model for model in required if model not in present],
    }


def _has_experiment_matrix_coverage(
    rows: list[dict[str, Any]],
    required_datasets: list[str],
    required_models: list[str],
) -> bool:
    coverage = _experiment_matrix_coverage(rows, required_datasets, required_models)
    return bool(rows) and not coverage["missing_cells"]


def _experiment_matrix_coverage(
    rows: list[dict[str, Any]],
    required_datasets: list[str],
    required_models: list[str],
) -> dict[str, Any]:
    required_splits = ("train", "inner_validation", "outer_holdout")
    required_presets = set(REQUIRED_ABLATION_PRESETS)
    missing_cells = []
    complete_cells = []
    for required_dataset in required_datasets:
        dataset_rows = [
            row
            for row in rows
            if _matches_dataset(required_dataset, [str(row.get("dataset_name") or "")])
        ]
        matched_dataset_names = sorted({str(row.get("dataset_name")) for row in dataset_rows if row.get("dataset_name")})
        for model in required_models:
            for split in required_splits:
                cell_rows = [
                    row
                    for row in dataset_rows
                    if str(row.get("model") or "") == str(model)
                    and str(row.get("split") or "") == split
                ]
                presets = {str(row.get("workflow_preset") or "") for row in cell_rows}
                missing = sorted(required_presets - presets)
                cell = {
                    "required_dataset": required_dataset,
                    "matched_dataset_names": matched_dataset_names,
                    "model": str(model),
                    "split": split,
                    "present_presets": sorted(presets),
                    "missing_presets": missing,
                    "task_count": sum(_as_int(row.get("task_count"), 0) for row in cell_rows),
                }
                if missing:
                    missing_cells.append(cell)
                else:
                    complete_cells.append(cell)
    return {
        "required_datasets": required_datasets,
        "required_models": [str(model) for model in required_models],
        "required_splits": list(required_splits),
        "required_presets": list(REQUIRED_ABLATION_PRESETS),
        "complete_cell_count": len(complete_cells),
        "missing_cell_count": len(missing_cells),
        "missing_cells": missing_cells[:30],
    }


def _planned_matrix_status(
    suite_manifests: list[dict[str, Any]],
    required_datasets: list[str],
    required_models: list[str],
) -> str:
    coverage = _planned_matrix_coverage(suite_manifests, required_datasets, required_models)
    if coverage["load_error_count"]:
        return "fail"
    if coverage["complete_manifest_count"]:
        return "infra_ready"
    return "incomplete"


def _planned_matrix_coverage(
    suite_manifests: list[dict[str, Any]],
    required_datasets: list[str],
    required_models: list[str],
) -> dict[str, Any]:
    records = []
    for record in suite_manifests:
        manifest = record.get("json", {}) or {}
        matrix = manifest.get("matrix_coverage", {}) or {}
        required_dataset_hits = {
            required: any(
                _matches_dataset(required, [str(spec.get("dataset_name") or "")])
                for plan in manifest.get("plans", []) or []
                for spec in plan.get("selected_run_specs", []) or []
            )
            for required in required_datasets
        }
        selected_models = sorted(
            {
                str(spec.get("model"))
                for plan in manifest.get("plans", []) or []
                for spec in plan.get("selected_run_specs", []) or []
                if spec.get("model")
            }
        )
        required_model_hits = {str(model): str(model) in selected_models for model in required_models}
        records.append(
            {
                "path": record.get("path"),
                "exists": record.get("exists"),
                "load_error": record.get("load_error"),
                "suite_name": manifest.get("suite_name"),
                "selected_run_count": manifest.get("selected_run_count", 0),
                "matrix_complete": bool(matrix.get("complete", False)),
                "missing_cell_count": matrix.get("missing_cell_count"),
                "complete_cell_count": matrix.get("complete_cell_count"),
                "required_dataset_hits": required_dataset_hits,
                "required_model_hits": required_model_hits,
            }
        )
    complete_records = [
        record
        for record in records
        if record["matrix_complete"]
        and all(record["required_dataset_hits"].values())
        and all(record["required_model_hits"].values())
    ]
    return {
        "required_datasets": required_datasets,
        "required_models": [str(model) for model in required_models],
        "manifest_count": len(records),
        "load_error_count": sum(1 for record in records if record.get("load_error")),
        "complete_manifest_count": len(complete_records),
        "records": records,
    }


def _execution_manifest_status(execution_manifests: list[dict[str, Any]]) -> str:
    evidence = _execution_manifest_evidence(execution_manifests)
    if evidence["load_error_count"]:
        return "fail"
    if evidence["ready_manifest_count"]:
        return "infra_ready"
    return "incomplete"


def _execution_manifest_evidence(execution_manifests: list[dict[str, Any]]) -> dict[str, Any]:
    records = []
    for record in execution_manifests:
        manifest = record.get("json", {}) or {}
        guardrails = manifest.get("guardrails", {}) or {}
        readiness = manifest.get("execution_readiness", {}) or {}
        git = manifest.get("git_provenance", {}) or {}
        batch_count = _as_int(manifest.get("batch_count"), 0)
        pending_run_count = _as_int(manifest.get("pending_run_count"), 0)
        batches = manifest.get("batches", []) or []
        batch_run_total = sum(_as_int(batch.get("run_count"), 0) for batch in batches)
        batch_hashes_present = all(
            bool(batch.get("suite_execute_command_sha256"))
            and bool(batch.get("run_ids_sha256"))
            and bool(batch.get("exact_run_commands_sha256"))
            for batch in batches
        )
        command_hashes_present = all(
            bool(command.get("command_sha256"))
            for batch in batches
            for command in batch.get("exact_run_commands", []) or []
        )
        records.append(
            {
                "path": record.get("path"),
                "exists": record.get("exists"),
                "load_error": record.get("load_error"),
                "suite_name": manifest.get("suite_name"),
                "suite_manifest_path": manifest.get("suite_manifest_path"),
                "suite_manifest_sha256_present": bool(manifest.get("suite_manifest_sha256")),
                "git_commit_present": bool(git.get("commit")),
                "git_dirty_recorded": git.get("dirty") is not None,
                "git_status_hash_present": bool(git.get("status_porcelain_sha256")),
                "batch_hashes_present": batch_hashes_present,
                "command_hashes_present": command_hashes_present,
                "pending_run_count": pending_run_count,
                "batch_count": batch_count,
                "batch_run_total": batch_run_total,
                "manifest_only_no_model_calls": guardrails.get("manifest_only_no_model_calls") is True,
                "requires_lab_api_for_execution": guardrails.get("requires_lab_api_for_execution") is True,
                "requires_source_guard_for_execution": guardrails.get("requires_source_guard_for_execution") is True,
                "requires_strict_sdk_nodes_for_execution": guardrails.get("requires_strict_sdk_nodes_for_execution")
                is True,
                "source_guard_status": (readiness.get("source_guard", {}) or {}).get("status"),
                "strict_sdk_status": (readiness.get("strict_sdk_gate", {}) or {}).get("status"),
                "command_binding_status": (readiness.get("command_binding_gate", {}) or {}).get("status"),
                "command_binding_invalid_count": _as_int(
                    (readiness.get("command_binding_gate", {}) or {}).get("invalid_command_count"),
                    0,
                ),
                "execution_allowed": readiness.get("execution_allowed"),
            }
        )
    ready_records = [
        record
        for record in records
        if record["suite_manifest_sha256_present"]
        and record["git_commit_present"]
        and record["git_dirty_recorded"]
        and record["git_status_hash_present"]
        and record["batch_hashes_present"]
        and record["command_hashes_present"]
        and record["pending_run_count"] == record["batch_run_total"]
        and record["batch_count"] > 0
        and record["manifest_only_no_model_calls"]
        and record["requires_lab_api_for_execution"]
        and record["requires_source_guard_for_execution"]
        and record["requires_strict_sdk_nodes_for_execution"]
        and record["source_guard_status"] == "pass"
        and record["strict_sdk_status"] == "pass"
        and record["command_binding_status"] == "pass"
        and record["command_binding_invalid_count"] == 0
    ]
    return {
        "manifest_count": len(records),
        "load_error_count": sum(1 for record in records if record.get("load_error")),
        "ready_manifest_count": len(ready_records),
        "records": records,
    }


def _has_clean_comparable_agent_presets(rows: list[dict[str, Any]], required_datasets: list[str]) -> bool:
    groups = _comparable_agent_preset_groups(rows, required_datasets)
    return (
        bool(groups)
        and all(item["has_agent_only_and_trusted_full"] for item in groups)
        and _agent_row_gate(rows)["clean"]
    )


def _has_full_ablation_preset_coverage(rows: list[dict[str, Any]], required_datasets: list[str]) -> bool:
    groups = _ablation_preset_coverage_groups(rows, required_datasets)
    return bool(groups) and all(item["has_required_presets"] for item in groups)


def _ablation_preset_coverage_groups(rows: list[dict[str, Any]], required_datasets: list[str]) -> list[dict[str, Any]]:
    grouped: dict[tuple[str, str, str, str], set[str]] = {}
    for row in rows:
        dataset = str(row.get("dataset_name") or "")
        if not any(_matches_dataset(required, [dataset]) for required in required_datasets):
            continue
        key = (
            dataset,
            str(row.get("model") or ""),
            str(row.get("split") or ""),
            str(row.get("fold") if row.get("fold") is not None else "allfolds"),
        )
        grouped.setdefault(key, set()).add(str(row.get("workflow_preset") or ""))
    groups = []
    required = set(REQUIRED_ABLATION_PRESETS)
    for (dataset, model, split, fold), presets in sorted(grouped.items()):
        missing = sorted(required - presets)
        groups.append(
            {
                "dataset_name": dataset,
                "model": model,
                "split": split,
                "fold": fold,
                "workflow_presets": sorted(presets),
                "missing_required_presets": missing,
                "has_required_presets": not missing,
            }
        )
    return groups


def _comparable_agent_preset_groups(rows: list[dict[str, Any]], required_datasets: list[str]) -> list[dict[str, Any]]:
    grouped: dict[tuple[str, str, str, str], set[str]] = {}
    for row in rows:
        dataset = str(row.get("dataset_name") or "")
        if not any(_matches_dataset(required, [dataset]) for required in required_datasets):
            continue
        key = (
            dataset,
            str(row.get("model") or ""),
            str(row.get("split") or ""),
            str(row.get("fold") if row.get("fold") is not None else "allfolds"),
        )
        grouped.setdefault(key, set()).add(str(row.get("workflow_preset") or ""))
    groups = []
    for (dataset, model, split, fold), presets in sorted(grouped.items()):
        groups.append(
            {
                "dataset_name": dataset,
                "model": model,
                "split": split,
                "fold": fold,
                "workflow_presets": sorted(presets),
                "has_agent_only_and_trusted_full": {"agent_only", "trusted_full"}.issubset(presets),
            }
        )
    return groups


def _agent_row_gate(rows: list[dict[str, Any]]) -> dict[str, Any]:
    strict_failures = sum(_as_int(row.get("strict_sdk_node_failure_count"), 0) for row in rows)
    recovered = sum(_as_int(row.get("sdk_recovered_after_error_count"), 0) for row in rows)
    official_repair = sum(_as_int(row.get("official_score_driven_repair_count"), 0) for row in rows)
    official_visible = sum(_as_int(row.get("official_score_visible_to_agent_count"), 0) for row in rows)
    bounded_repair_violations = sum(
        _as_int(row.get("bounded_repair_policy_violation_count"), 0)
        for row in rows
    )
    legacy_like = [
        {
            "dataset_name": row.get("dataset_name"),
            "model": row.get("model"),
            "workflow_preset": row.get("workflow_preset"),
            "split": row.get("split"),
            "sdk_node_count": row.get("sdk_node_count"),
        }
        for row in rows
        if _as_int(row.get("sdk_node_count"), 0) <= 0
    ]
    bounded_repair_violation_rows = [
        {
            "dataset_name": row.get("dataset_name"),
            "model": row.get("model"),
            "workflow_preset": row.get("workflow_preset"),
            "split": row.get("split"),
            "bounded_repair_policy_violation_count": row.get(
                "bounded_repair_policy_violation_count",
            ),
        }
        for row in rows
        if _as_int(row.get("bounded_repair_policy_violation_count"), 0) > 0
    ]
    return {
        "clean": not legacy_like
        and strict_failures == 0
        and recovered == 0
        and official_repair == 0
        and official_visible == 0
        and bounded_repair_violations == 0,
        "rows_without_sdk_nodes": legacy_like[:20],
        "strict_sdk_node_failure_count": strict_failures,
        "sdk_recovered_after_error_count": recovered,
        "official_score_driven_repair_count": official_repair,
        "official_score_visible_to_agent_count": official_visible,
        "bounded_repair_policy_violation_count": bounded_repair_violations,
        "rows_with_bounded_repair_violations": bounded_repair_violation_rows[:20],
    }


def _rows_have_metrics(rows: list[dict[str, Any]]) -> bool:
    required = {"trusted_accuracy", "task_count", "avg_sdk_cost_usd", "avg_execution_time_sec"}
    return bool(rows) and all(required.issubset(row.keys()) and _as_int(row.get("task_count"), 0) > 0 for row in rows)


def _rows_have_reproducibility_coverage(rows: list[dict[str, Any]]) -> bool:
    return bool(rows) and _reproducibility_coverage_gate(rows)["complete"]


def _reproducibility_coverage_gate(rows: list[dict[str, Any]]) -> dict[str, Any]:
    required_fields = {
        "full_reproducibility_count",
        "full_reproducibility_rate",
        "reproducibility_field_counts",
        "trajectory_hash_present_count",
    }
    rows_missing = []
    incomplete_rows = []
    for row in rows:
        task_count = _as_int(row.get("task_count"), 0)
        missing = sorted(field for field in required_fields if field not in row)
        if missing:
            rows_missing.append(
                {
                    "dataset_name": row.get("dataset_name"),
                    "model": row.get("model"),
                    "workflow_preset": row.get("workflow_preset"),
                    "split": row.get("split"),
                    "missing_fields": missing,
                }
            )
            continue
        full_count = _as_int(row.get("full_reproducibility_count"), 0)
        if task_count > 0 and full_count < task_count:
            incomplete_rows.append(
                {
                    "dataset_name": row.get("dataset_name"),
                    "model": row.get("model"),
                    "workflow_preset": row.get("workflow_preset"),
                    "split": row.get("split"),
                    "task_count": task_count,
                    "full_reproducibility_count": full_count,
                    "reproducibility_field_counts": row.get("reproducibility_field_counts", {}),
                }
            )
    return {
        "complete": bool(rows) and not rows_missing and not incomplete_rows,
        "checked_fields": sorted(required_fields),
        "rows_missing_fields": rows_missing[:20],
        "rows_with_incomplete_reproducibility": incomplete_rows[:20],
    }


def _rows_have_contribution_attribution(rows: list[dict[str, Any]]) -> bool:
    return bool(rows) and _contribution_attribution_gate(rows)["complete"]


def _contribution_attribution_gate(rows: list[dict[str, Any]]) -> dict[str, Any]:
    required_fields = {
        "sdk_node_distribution",
        "sdk_backend_distribution",
        "workflow_feature_enabled_distribution",
        "workflow_feature_stage_distribution",
        "workflow_feature_source_distribution",
        "grounding_contract_present_count",
        "plan_ir_present_count",
        "agent_runtime_contract_present_count",
        "public_validator_ran_count",
        "public_validator_contract_check_count",
        "validator_check_name_distribution",
        "operator_skill_count",
        "operator_skill_source_distribution",
        "operator_skill_capability_distribution",
        "operator_skill_matched_failure_distribution",
        "error_rule_count",
        "error_rule_source_distribution",
        "error_rule_capability_distribution",
        "error_rule_matched_failure_distribution",
    }
    rows_missing = []
    for row in rows:
        missing = sorted(field for field in required_fields if field not in row)
        if missing:
            rows_missing.append(
                {
                    "dataset_name": row.get("dataset_name"),
                    "model": row.get("model"),
                    "workflow_preset": row.get("workflow_preset"),
                    "split": row.get("split"),
                    "missing_fields": missing,
                }
            )
    return {
        "complete": bool(rows) and not rows_missing,
        "checked_fields": sorted(required_fields),
        "rows_missing_fields": rows_missing[:20],
    }


def _matches_dataset(required: str, names: set[str] | list[str]) -> bool:
    aliases = _dataset_aliases(required)
    return any(_normalize_dataset_name(str(name)) in aliases for name in names)


def _dataset_aliases(required: str) -> set[str]:
    normalized = _normalize_dataset_name(required)
    aliases = {normalized}
    if normalized == "ritbench":
        aliases.update({"ritbench_sample", "ritbenchsample"})
    if normalized == "spreadsheetbench":
        aliases.update(
            {
                "spreadsheetbench_verified",
                "spreadsheetbenchverified",
                "spreadsheetbench_verified_400_public",
                "spreadsheetbenchverified400public",
                "spreadsheet_bench",
                "spreadsheet_bench_verified",
                "spreadsheet_bench_verified_400_public",
            }
        )
    return aliases


def _normalize_dataset_name(value: str) -> str:
    return "".join(char.lower() if char.isalnum() else "_" for char in value).strip("_")


def _slug(value: str) -> str:
    return "".join(char.lower() if char.isalnum() else "_" for char in value).strip("_")


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _next_required_actions(requirements: list[dict[str, Any]]) -> list[str]:
    actions = []
    statuses = {item["name"]: item["status"] for item in requirements}
    if statuses.get("real_result_rows") != "pass":
        actions.append("Set a lab API key with DF_API_KEY or QDF_API_KEY, keep personal keys unset, then execute the planned runs.")
    if statuses.get("artifact_secret_scan") == "incomplete":
        actions.append("Run artifact_secret_scan over experiment artifacts and attach the report to completion audit.")
    if statuses.get("artifact_secret_scan") == "fail":
        actions.append("Remove leaked secret values from artifacts, rotate affected credentials, and rerun the secret scan.")
    if statuses.get("split_design") == "incomplete":
        actions.append("Generate split design audit reports for public train/inner_validation/outer_holdout and CV folds.")
    if statuses.get("split_design") == "fail":
        actions.append("Fix split manifests before execution: require non-empty train, inner_validation, outer_holdout, and CV fold assignments.")
    if statuses.get("external_holdout_inventory") == "incomplete":
        actions.append("Add at least one valid non-benchmark external holdout dataset to the inventory before claiming cross-dataset generalization.")
    for item in requirements:
        if item["name"].startswith("dataset_") and item["status"] == "incomplete":
            actions.append(f"Add or point the inventory to the missing dataset for: {item['description']}.")
    if statuses.get("model_coverage") == "incomplete":
        actions.append("Run all required base models before comparing model effects.")
    if statuses.get("planned_experiment_matrix") == "incomplete":
        actions.append("Build a clean suite manifest whose planned runs cover every required dataset/model/split cell.")
    if statuses.get("planned_execution_batches") == "incomplete":
        actions.append("Generate a suite execution manifest so pending runs are batched and resumable before execution.")
    if statuses.get("experiment_matrix_coverage") == "incomplete":
        actions.append("Run every required dataset/model/split cell with the full preset ladder before claiming cross-model generalization.")
    if statuses.get("cross_validation_holdout") != "pass":
        actions.append("Run train, inner_validation, and outer_holdout splits before claiming generalization.")
    if statuses.get("agent_attribution") != "pass":
        actions.append("Run at least agent_only and trusted_full presets so Agent-only and full-system gains stay separable.")
    if statuses.get("ablation_preset_coverage") != "pass":
        actions.append("Run the full preset ladder: agent_only, agent_grounding, agent_grounding_plan, agent_grounding_validators, and trusted_full.")
    if statuses.get("workflow_search_holdout_isolation") not in {"pass", "infra_ready"}:
        actions.append("Regenerate workflow search reports using train/inner_validation for selection and outer_holdout only for evaluation.")
    if statuses.get("contribution_attribution") != "pass":
        actions.append("Regenerate ablation and final reports with SDK, grounding, PlanIR, validator, and operator attribution fields.")
    if statuses.get("accuracy_cost_time") != "pass":
        actions.append("Regenerate ablation and final reports after outcomes exist so accuracy, cost, and time are tied to artifacts.")
    return actions


def _compact_records(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "path": item.get("path"),
            "exists": item.get("exists"),
            "load_error": item.get("load_error"),
            "schema_version": (item.get("json", {}) or {}).get("schema_version"),
        }
        for item in records
    ]


def _load_json_record(path: str | Path) -> dict[str, Any]:
    item = Path(path)
    record = {"path": str(item), "exists": item.exists()}
    try:
        record["json"] = json.loads(item.read_text(encoding="utf-8"))
    except Exception as exc:
        record["load_error"] = repr(exc)
        record["json"] = {}
    return record


def write_completion_audit(audit: dict[str, Any], output_format: str, handle: TextIO) -> None:
    if output_format == "json":
        handle.write(json.dumps(audit, indent=2, ensure_ascii=False, default=str))
        handle.write("\n")
        return
    if output_format != "markdown":
        raise ValueError(f"unsupported format: {output_format}")
    handle.write(_format_markdown(audit))


def _format_markdown(audit: dict[str, Any]) -> str:
    summary = audit.get("summary", {}) or {}
    lines = [
        "# DataFlow Table Completion Audit",
        "",
        f"Status: **{audit.get('status')}**",
        "",
        "| Metric | Value |",
        "| --- | ---: |",
        f"| Result rows | {summary.get('result_row_count', 0)} |",
        f"| Passing requirements | {summary.get('pass_count', 0)} |",
        f"| Infra-ready requirements | {summary.get('infra_ready_count', 0)} |",
        f"| Incomplete requirements | {summary.get('incomplete_count', 0)} |",
        f"| Failed requirements | {summary.get('fail_count', 0)} |",
        "",
        "| Requirement | Status | Evidence |",
        "| --- | --- | --- |",
    ]
    for item in audit.get("requirements", []) or []:
        lines.append(
            "| {name} | {status} | {evidence} |".format(
                name=item.get("name", ""),
                status=item.get("status", ""),
                evidence=json.dumps(item.get("evidence", {}), ensure_ascii=False, sort_keys=True),
            )
        )
    actions = audit.get("next_required_actions", []) or []
    if actions:
        lines.extend(["", "## Next Required Actions", ""])
        lines.extend(f"- {action}" for action in actions)
    lines.append("")
    return "\n".join(lines)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Audit completion status against the trusted DataFlow Table goal.")
    parser.add_argument("--final-report", nargs="*", default=[])
    parser.add_argument("--checkpoint", nargs="*", default=[])
    parser.add_argument("--inventory", nargs="*", default=[])
    parser.add_argument("--source-guard", nargs="*", default=[])
    parser.add_argument("--secret-scan", nargs="*", default=[])
    parser.add_argument("--split-design", nargs="*", default=[])
    parser.add_argument("--workflow-search", nargs="*", default=[])
    parser.add_argument("--suite-manifest", nargs="*", default=[])
    parser.add_argument("--execution-manifest", nargs="*", default=[])
    parser.add_argument("--required-dataset", action="append", default=[])
    parser.add_argument("--required-model", action="append", default=[])
    parser.add_argument("--format", choices=["json", "markdown"], default="json")
    parser.add_argument("--output")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    audit = build_completion_audit(
        final_report_paths=args.final_report,
        checkpoint_paths=args.checkpoint,
        inventory_paths=args.inventory,
        source_guard_paths=args.source_guard,
        secret_scan_paths=args.secret_scan,
        split_design_paths=args.split_design,
        workflow_search_paths=args.workflow_search,
        suite_manifest_paths=args.suite_manifest,
        execution_manifest_paths=args.execution_manifest,
        required_datasets=args.required_dataset or None,
        required_models=args.required_model or None,
    )
    if args.output:
        path = Path(args.output)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as handle:
            write_completion_audit(audit, args.format, handle)
    else:
        write_completion_audit(audit, args.format, sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
