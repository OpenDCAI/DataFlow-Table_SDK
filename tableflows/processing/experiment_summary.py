"""Offline aggregation for processing run summaries.

This module only reads existing ``run_summary.json`` files under an outcomes
directory. It does not invoke the processing workflow, LLMs, validators, or any
benchmark hidden/eval assets.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Iterable, TextIO

from tableflows.processing.failure_taxonomy import (
    categorize_failure_counts,
    explain_failure_distribution,
)
from tableflows.processing.trusted_run_audit import audit_run_summary


RUN_SUMMARY_NAME = "run_summary.json"
RAW_CORRECT_THRESHOLD = 0.999


def build_experiment_summary(
    outcomes_dir: str | Path,
    *,
    split_manifest_path: str | Path | None = None,
) -> dict[str, Any]:
    """Build a JSON-friendly report from existing run summaries."""

    root = Path(outcomes_dir).expanduser().resolve()
    if not root.exists():
        raise FileNotFoundError(f"outcomes_dir does not exist: {root}")
    if not root.is_dir():
        raise NotADirectoryError(f"outcomes_dir is not a directory: {root}")

    discovered = _load_run_summaries(root)
    aggregate_summaries = [item for item in discovered if _is_aggregate_summary(item["summary"])]
    task_summaries = [item for item in discovered if _is_task_summary(item["summary"])]

    task_records = [_record_from_task_summary(item) for item in task_summaries]
    record_source = "per_task_run_summary"
    if not task_records:
        task_records = _records_from_aggregate_summaries(aggregate_summaries)
        record_source = "aggregate_records"

    aggregate_summary = _select_aggregate_summary(root, aggregate_summaries)
    aggregate_report = aggregate_summary["summary"] if aggregate_summary else {}
    if split_manifest_path is None and aggregate_report.get("split_manifest"):
        split_manifest_path = aggregate_report.get("split_manifest")
    split_lookup = _load_split_lookup(split_manifest_path)
    split_annotation = {"matched_count": 0, "unmatched_count": 0, "unmatched_tasks": []}
    if split_lookup:
        split_annotation = _annotate_records_with_splits(task_records, split_lookup)

    return _build_report(
        root=root,
        discovered=discovered,
        aggregate_summaries=aggregate_summaries,
        aggregate_summary=aggregate_summary,
        aggregate_report=aggregate_report,
        task_summaries=task_summaries,
        task_records=task_records,
        record_source=record_source,
        split_manifest_path=str(split_manifest_path) if split_manifest_path else None,
        split_annotation=split_annotation,
    )


def _load_run_summaries(root: Path) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for path in sorted(root.rglob(RUN_SUMMARY_NAME)):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            items.append(
                {
                    "path": path,
                    "relative_path": _relative_path(path, root),
                    "summary": {},
                    "load_error": str(exc),
                }
            )
            continue
        if isinstance(data, dict):
            items.append(
                {
                    "path": path,
                    "relative_path": _relative_path(path, root),
                    "summary": data,
                    "load_error": None,
                }
            )
    return items


def _is_aggregate_summary(summary: dict[str, Any]) -> bool:
    return isinstance(summary.get("records"), list) and (
        "task_count" in summary
        or "raw_accuracy" in summary
        or "accuracy" in summary
        or str(summary.get("schema_version", "")).startswith("p0.aggregate")
    )


def _is_task_summary(summary: dict[str, Any]) -> bool:
    return "task_name" in summary and isinstance(summary.get("attribution"), dict)


def _select_aggregate_summary(
    root: Path,
    aggregate_summaries: list[dict[str, Any]],
) -> dict[str, Any] | None:
    if not aggregate_summaries:
        return None

    root_summary = root / RUN_SUMMARY_NAME
    for item in aggregate_summaries:
        if item["path"] == root_summary:
            return item

    return max(
        aggregate_summaries,
        key=lambda item: int(item["summary"].get("task_count", 0) or len(item["summary"].get("records", []) or [])),
    )


def _record_from_task_summary(item: dict[str, Any]) -> dict[str, Any]:
    summary = item["summary"]
    trusted_audit = _trusted_audit_for_summary(item["path"])
    trusted_audit_issues = trusted_audit.get("issues", []) if isinstance(trusted_audit, dict) else []
    attribution = summary.get("attribution", {}) or {}
    workflow_config = summary.get("workflow_config", {}) or {}
    workflow_features = summary.get("workflow_features", {}) or {}
    git = summary.get("git", {}) if isinstance(summary.get("git"), dict) else {}
    artifact_hashes = summary.get("artifact_hashes", {}) if isinstance(summary.get("artifact_hashes"), dict) else {}
    output_files = summary.get("output_files", []) if isinstance(summary.get("output_files"), list) else []
    output_artifact_hash_complete = bool(output_files) and all(str(path) in artifact_hashes for path in output_files)
    output_artifact_hash_verified = output_artifact_hash_complete and all(
        _artifact_hash_matches(str(path), str(artifact_hashes.get(str(path))), item["path"].parent)
        for path in output_files
    )
    trajectory_path = str(summary.get("trajectory_path") or "")
    trajectory_sha256 = str(summary.get("trajectory_sha256") or "")
    trajectory_hash_verified = bool(trajectory_path and trajectory_sha256) and _artifact_hash_matches(
        trajectory_path,
        trajectory_sha256,
        item["path"].parent,
    )
    experiment_run_id = workflow_config.get("experiment_run_id")
    experiment_plan = workflow_config.get("experiment_plan")
    experiment_plan_sha = workflow_config.get("experiment_plan_sha256")
    split_manifest = workflow_config.get("split_manifest")
    split_manifest_sha = workflow_config.get("split_manifest_sha256")
    score = _as_float(summary.get("score"), 0.0)
    raw_correct = _as_bool(attribution.get("raw_correct_999"), score >= RAW_CORRECT_THRESHOLD)
    trusted_eligible = _as_bool(attribution.get("trusted_eligible"), False)
    agent_only_eligible = _as_bool(attribution.get("agent_only_eligible"), False)
    sdk_nodes = _dedupe_sdk_nodes(attribution.get("sdk_nodes", []) or [])
    sdk_cost_usd = _sum_sdk_cost(sdk_nodes)
    sdk_recovered_after_error_count = sum(
        int(bool(node.get("recovered_after_error", False)))
        for node in sdk_nodes
        if isinstance(node, dict)
    )
    execution_time_sec = _as_float(summary.get("execution_time_sec"), 0.0)
    artifact_shape = _artifact_shape_from_diff(summary.get("artifact_diff", {}))

    return {
        "task": summary.get("task_name") or item["path"].parent.name,
        "model": summary.get("model"),
        "workflow_preset": workflow_config.get("workflow_preset"),
        "strict_claude_sdk_nodes": _as_bool(workflow_config.get("strict_claude_sdk_nodes"), False),
        "workflow_features": workflow_features.get("features", {}),
        "workflow_feature_provenance": workflow_features.get("enabled_feature_provenance", {}),
        "grounding_contract_present": _as_bool(attribution.get("grounding_contract_present"), False),
        "intent_contract_recovered": _as_bool(
            attribution.get("intent_contract_recovered"),
            False,
        ),
        "intent_contract_missing_fields": _as_str_list(
            attribution.get("intent_contract_missing_fields")
        ),
        "plan_ir_present": _as_bool(attribution.get("plan_ir_present"), False),
        "agent_runtime_contract_present": _as_bool(
            attribution.get("agent_runtime_contract_present"),
            False,
        ),
        "score": score,
        "success": bool(summary.get("success", False)),
        "execution_time_sec": execution_time_sec,
        "sdk_cost_usd": sdk_cost_usd,
        "has_billing": sdk_cost_usd > 0.0,
        "artifact_diff_present": isinstance(summary.get("artifact_diff"), dict),
        **artifact_shape,
        "git_commit_present": bool(git.get("commit")),
        "git_status_present": "status_porcelain" in git or "status_short" in git,
        "git_status_hash_present": bool(git.get("status_porcelain_sha256")),
        "workflow_config_hash_present": bool(workflow_config.get("config_sha256")),
        "workflow_variants_hash_present": bool(workflow_config.get("workflow_variants_sha256")),
        "experiment_run_id_present": bool(experiment_run_id),
        "experiment_plan_hash_present": bool(experiment_plan and experiment_plan_sha),
        "split_manifest_hash_present": not bool(split_manifest) or bool(split_manifest_sha),
        "artifact_hashes_present": bool(artifact_hashes),
        "output_artifact_hash_complete": output_artifact_hash_complete,
        "output_artifact_hash_verified": output_artifact_hash_verified,
        "trajectory_path_present": bool(trajectory_path),
        "trajectory_hash_present": bool(trajectory_sha256),
        "trajectory_hash_verified": trajectory_hash_verified,
        "raw_correct_999": raw_correct,
        "trusted_eligible": trusted_eligible,
        "trusted_correct": raw_correct and trusted_eligible,
        "agent_only_eligible": agent_only_eligible,
        "agent_only_correct": raw_correct and agent_only_eligible,
        "sdk_node_count": len(sdk_nodes),
        "strict_sdk_node_failure_count": _as_int(
            attribution.get("strict_sdk_node_failure_count"),
            0,
        ),
        "strict_sdk_node_failures": attribution.get("strict_sdk_node_failures", []) or [],
        "sdk_nodes": sdk_nodes,
        "sdk_recovered_after_error_count": sdk_recovered_after_error_count,
        "operator_skill_count": _as_int(attribution.get("operator_skill_count"), 0),
        "operator_skills": _operator_skill_names(attribution.get("operator_skills", []) or []),
        "operator_skill_records": _operator_skill_records(attribution.get("operator_skills", []) or []),
        "error_rule_count": _as_int(attribution.get("error_rule_count"), 0),
        "error_rules": _error_rule_names(attribution.get("error_rules", []) or []),
        "error_rule_records": _error_rule_records(attribution.get("error_rules", []) or []),
        "public_validator_ran": _as_bool(attribution.get("public_validator_ran"), False),
        "public_validator_contract_checks": _as_bool(
            attribution.get("public_validator_contract_checks"),
            False,
        ),
        "public_validator_check_names": _as_str_list(attribution.get("public_validator_check_names")),
        "public_failure_codes": _as_str_list(attribution.get("public_failure_codes")),
        "repair_policy": attribution.get("repair_policy", {}) or {},
        "repair_attempt_count": _as_int(attribution.get("repair_attempt_count"), 0),
        "max_repair_attempts": _as_int(attribution.get("max_repair_attempts"), 0),
        "public_repair_signal_present": _as_bool(
            attribution.get("public_repair_signal_present"),
            False,
        ),
        "runtime_error_repair_signal": _as_bool(
            attribution.get("runtime_error_repair_signal"),
            False,
        ),
        "bounded_repair_policy_satisfied": _as_bool(
            attribution.get("bounded_repair_policy_satisfied"),
            False,
        ),
        "official_score_visible_to_agent_state": _as_bool(
            attribution.get("official_score_visible_to_agent_state"),
            False,
        ),
        "official_score_driven_repair": _as_bool(
            attribution.get("official_score_driven_repair"),
            False,
        ),
        "trusted_audit_status": trusted_audit.get("status", "missing"),
        "trusted_audit_fail_count": _as_int((trusted_audit.get("issue_counts", {}) or {}).get("fail"), 0),
        "trusted_audit_warn_count": _as_int((trusted_audit.get("issue_counts", {}) or {}).get("warn"), 0),
        "trusted_audit_issue_codes": sorted(
            {
                str(issue.get("code"))
                for issue in trusted_audit_issues
                if isinstance(issue, dict) and issue.get("code")
            }
        ),
        "run_summary_path": item["relative_path"],
    }


def _records_from_aggregate_summaries(aggregate_summaries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    selected = _select_aggregate_summary(Path("."), aggregate_summaries)
    if not selected:
        return []

    records = selected["summary"].get("records", []) or []
    normalized: list[dict[str, Any]] = []
    for index, record in enumerate(records):
        if not isinstance(record, dict):
            continue
        score = _as_float(record.get("score"), 0.0)
        raw_correct = _as_bool(
            record.get("raw_correct_999", record.get("correct")),
            score >= RAW_CORRECT_THRESHOLD,
        )
        trusted_eligible = _as_bool(record.get("trusted_eligible"), False)
        agent_only_eligible = _as_bool(record.get("agent_only_eligible"), False)
        sdk_node_count = _as_int(record.get("sdk_node_count"), 0)
        sdk_cost_usd = _as_float(record.get("sdk_cost_usd"), 0.0)
        normalized.append(
            {
                "task": record.get("task") or record.get("task_name") or f"record_{index + 1}",
                "model": record.get("model"),
                "workflow_preset": record.get("workflow_preset"),
                "strict_claude_sdk_nodes": _as_bool(record.get("strict_claude_sdk_nodes"), False),
                "workflow_features": record.get("workflow_features", {}),
                "workflow_feature_provenance": record.get("workflow_feature_provenance", {}),
                "grounding_contract_present": _as_bool(record.get("grounding_contract_present"), False),
                "intent_contract_recovered": _as_bool(record.get("intent_contract_recovered"), False),
                "intent_contract_missing_fields": _as_str_list(
                    record.get("intent_contract_missing_fields")
                ),
                "plan_ir_present": _as_bool(record.get("plan_ir_present"), False),
                "agent_runtime_contract_present": _as_bool(
                    record.get("agent_runtime_contract_present"),
                    False,
                ),
                "score": score,
                "success": bool(record.get("success", False)),
                "execution_time_sec": _as_float(record.get("execution_time_sec"), 0.0),
                "sdk_cost_usd": sdk_cost_usd,
                "has_billing": _as_bool(record.get("has_billing"), sdk_cost_usd > 0.0),
                "artifact_diff_present": _as_bool(record.get("artifact_diff_present"), False),
                "output_file_count": _as_int(record.get("output_file_count"), 0),
                "output_tabular_count": _as_int(record.get("output_tabular_count"), 0),
                "output_read_error_count": _as_int(record.get("output_read_error_count"), 0),
                "output_empty_count": _as_int(record.get("output_empty_count"), 0),
                "total_output_rows": _as_int(record.get("total_output_rows"), 0),
                "output_file_names": _as_str_list(record.get("output_file_names")),
                "output_artifact_shapes": record.get("output_artifact_shapes", []) or [],
                "git_commit_present": _as_bool(record.get("git_commit_present"), False),
                "git_status_present": _as_bool(record.get("git_status_present"), False),
                "git_status_hash_present": _as_bool(record.get("git_status_hash_present"), False),
                "workflow_config_hash_present": _as_bool(record.get("workflow_config_hash_present"), False),
                "workflow_variants_hash_present": _as_bool(record.get("workflow_variants_hash_present"), False),
                "experiment_run_id_present": _as_bool(record.get("experiment_run_id_present"), False),
                "experiment_plan_hash_present": _as_bool(record.get("experiment_plan_hash_present"), False),
                "split_manifest_hash_present": _as_bool(record.get("split_manifest_hash_present"), False),
                "artifact_hashes_present": _as_bool(record.get("artifact_hashes_present"), False),
                "output_artifact_hash_complete": _as_bool(record.get("output_artifact_hash_complete"), False),
                "output_artifact_hash_verified": _as_bool(record.get("output_artifact_hash_verified"), False),
                "trajectory_path_present": _as_bool(record.get("trajectory_path_present"), False),
                "trajectory_hash_present": _as_bool(record.get("trajectory_hash_present"), False),
                "trajectory_hash_verified": _as_bool(record.get("trajectory_hash_verified"), False),
                "raw_correct_999": raw_correct,
                "trusted_eligible": trusted_eligible,
                "trusted_correct": raw_correct and trusted_eligible,
                "agent_only_eligible": agent_only_eligible,
                "agent_only_correct": raw_correct and agent_only_eligible,
                "sdk_node_count": sdk_node_count,
                "strict_sdk_node_failure_count": _as_int(
                    record.get("strict_sdk_node_failure_count"),
                    0,
                ),
                "strict_sdk_node_failures": record.get("strict_sdk_node_failures", []) or [],
                "sdk_nodes": [],
                "sdk_recovered_after_error_count": _as_int(
                    record.get("sdk_recovered_after_error_count"),
                    0,
                ),
                "operator_skill_count": _as_int(record.get("operator_skill_count"), 0),
                "operator_skills": _operator_skill_names(record.get("operator_skills", []) or []),
                "operator_skill_records": _operator_skill_records(record.get("operator_skills", []) or []),
                "error_rule_count": _as_int(record.get("error_rule_count"), 0),
                "error_rules": _error_rule_names(record.get("error_rules", []) or []),
                "error_rule_records": _error_rule_records(record.get("error_rules", []) or []),
                "public_validator_ran": _as_bool(record.get("public_validator_ran"), False),
                "public_validator_contract_checks": _as_bool(
                    record.get("public_validator_contract_checks"),
                    False,
                ),
                "public_validator_check_names": _as_str_list(record.get("public_validator_check_names")),
                "public_failure_codes": _as_str_list(record.get("public_failure_codes")),
                "official_score_visible_to_agent_state": _as_bool(
                    record.get("official_score_visible_to_agent_state"),
                    False,
                ),
                "official_score_driven_repair": _as_bool(
                    record.get("official_score_driven_repair"),
                    False,
                ),
                "run_summary_path": record.get("run_summary_path"),
            }
        )
    return normalized


def _build_report(
    *,
    root: Path,
    discovered: list[dict[str, Any]],
    aggregate_summaries: list[dict[str, Any]],
    aggregate_summary: dict[str, Any] | None,
    aggregate_report: dict[str, Any],
    task_summaries: list[dict[str, Any]],
    task_records: list[dict[str, Any]],
    record_source: str,
    split_manifest_path: str | None,
    split_annotation: dict[str, Any],
) -> dict[str, Any]:
    task_count = len(task_records)
    raw_correct_count = sum(int(record["raw_correct_999"]) for record in task_records)
    trusted_eligible_count = sum(int(record["trusted_eligible"]) for record in task_records)
    trusted_correct_count = sum(int(record["trusted_correct"]) for record in task_records)
    agent_only_eligible_count = sum(int(record["agent_only_eligible"]) for record in task_records)
    agent_only_correct_count = sum(int(record["agent_only_correct"]) for record in task_records)
    scores = [_as_float(record.get("score"), 0.0) for record in task_records]
    total_execution_time_sec = sum(_as_float(record.get("execution_time_sec"), 0.0) for record in task_records)
    total_sdk_cost_usd = sum(_as_float(record.get("sdk_cost_usd"), 0.0) for record in task_records)
    billed_records = [record for record in task_records if _as_bool(record.get("has_billing"), False)]
    billed_count = len(billed_records)
    artifact_diff_present_count = sum(int(record.get("artifact_diff_present", False)) for record in task_records)
    output_file_total = sum(_as_int(record.get("output_file_count"), 0) for record in task_records)
    output_tabular_total = sum(_as_int(record.get("output_tabular_count"), 0) for record in task_records)
    output_read_error_total = sum(_as_int(record.get("output_read_error_count"), 0) for record in task_records)
    output_empty_total = sum(_as_int(record.get("output_empty_count"), 0) for record in task_records)
    total_output_rows = sum(_as_int(record.get("total_output_rows"), 0) for record in task_records)
    zero_output_file_count = sum(
        int(_as_int(record.get("output_file_count"), 0) == 0)
        for record in task_records
    )
    output_file_name_counts = Counter(
        name
        for record in task_records
        for name in _as_str_list(record.get("output_file_names"))
    )
    reproducibility_fields = (
        "git_commit_present",
        "git_status_present",
        "git_status_hash_present",
        "workflow_config_hash_present",
        "workflow_variants_hash_present",
        "experiment_run_id_present",
        "experiment_plan_hash_present",
        "split_manifest_hash_present",
        "artifact_hashes_present",
        "output_artifact_hash_complete",
        "output_artifact_hash_verified",
        "trajectory_path_present",
        "trajectory_hash_present",
        "trajectory_hash_verified",
    )
    reproducibility_counts = {
        field: sum(int(_as_bool(record.get(field), False)) for record in task_records)
        for field in reproducibility_fields
    }
    experiment_run_id_present_count = sum(
        int(_as_bool(record.get("experiment_run_id_present"), False))
        for record in task_records
    )
    experiment_plan_hash_present_count = sum(
        int(_as_bool(record.get("experiment_plan_hash_present"), False))
        for record in task_records
    )
    split_manifest_hash_present_count = sum(
        int(_as_bool(record.get("split_manifest_hash_present"), False))
        for record in task_records
    )
    full_reproducibility_count = sum(
        int(all(_as_bool(record.get(field), False) for field in reproducibility_fields))
        for record in task_records
    )
    billed_raw_correct_count = sum(int(record["raw_correct_999"]) for record in billed_records)
    billed_trusted_correct_count = sum(int(record["trusted_correct"]) for record in billed_records)
    billed_agent_only_correct_count = sum(int(record["agent_only_correct"]) for record in billed_records)

    failure_codes = Counter(
        code
        for record in task_records
        for code in _as_str_list(record.get("public_failure_codes"))
    )
    if not failure_codes and isinstance(aggregate_report.get("public_failure_code_counts"), dict):
        failure_codes.update(
            {
                str(code): _as_int(count, 0)
                for code, count in aggregate_report["public_failure_code_counts"].items()
            }
        )
    validator_check_names = Counter(
        check
        for record in task_records
        for check in _as_str_list(record.get("public_validator_check_names"))
    )
    workflow_feature_enabled_counts = Counter(
        feature
        for record in task_records
        for feature, enabled in (record.get("workflow_features", {}) or {}).items()
        if bool(enabled)
    )
    workflow_feature_stage_counts = Counter(
        str(metadata.get("stage"))
        for record in task_records
        for metadata in (record.get("workflow_feature_provenance", {}) or {}).values()
        if isinstance(metadata, dict) and metadata.get("stage")
    )
    workflow_feature_source_counts = Counter(
        str(metadata.get("source"))
        for record in task_records
        for metadata in (record.get("workflow_feature_provenance", {}) or {}).values()
        if isinstance(metadata, dict) and metadata.get("source")
    )
    aggregate_workflow_features = aggregate_report.get("workflow_feature_coverage", {})
    if not isinstance(aggregate_workflow_features, dict):
        aggregate_workflow_features = {}
    if not workflow_feature_enabled_counts and isinstance(aggregate_workflow_features.get("enabled_counts"), dict):
        workflow_feature_enabled_counts.update(
            {
                str(name): _as_int(count, 0)
                for name, count in aggregate_workflow_features["enabled_counts"].items()
            }
        )
    if not workflow_feature_stage_counts and isinstance(aggregate_workflow_features.get("stage_counts"), dict):
        workflow_feature_stage_counts.update(
            {
                str(name): _as_int(count, 0)
                for name, count in aggregate_workflow_features["stage_counts"].items()
            }
        )
    if not workflow_feature_source_counts and isinstance(aggregate_workflow_features.get("source_counts"), dict):
        workflow_feature_source_counts.update(
            {
                str(name): _as_int(count, 0)
                for name, count in aggregate_workflow_features["source_counts"].items()
            }
        )
    grounding_contract_present_count = sum(
        int(_as_bool(record.get("grounding_contract_present"), False))
        for record in task_records
    )
    if grounding_contract_present_count == 0:
        grounding_contract_present_count = _as_int(
            aggregate_workflow_features.get("grounding_contract_present_count"),
            0,
        )
    intent_contract_recovered_count = sum(
        int(_as_bool(record.get("intent_contract_recovered"), False))
        for record in task_records
    )
    if intent_contract_recovered_count == 0:
        intent_contract_recovered_count = _as_int(
            aggregate_workflow_features.get(
                "intent_contract_recovered_count",
                aggregate_report.get("intent_contract_recovered_count", 0),
            ),
            0,
        )
    intent_contract_missing_field_counts = Counter(
        field
        for record in task_records
        for field in _as_str_list(record.get("intent_contract_missing_fields"))
    )
    aggregate_missing_fields = aggregate_workflow_features.get("intent_contract_missing_field_counts")
    if not isinstance(aggregate_missing_fields, dict):
        aggregate_missing_fields = aggregate_report.get("intent_contract_missing_field_counts", {})
    if not intent_contract_missing_field_counts and isinstance(aggregate_missing_fields, dict):
        intent_contract_missing_field_counts.update(
            {
                str(name): _as_int(count, 0)
                for name, count in aggregate_missing_fields.items()
            }
        )
    plan_ir_present_count = sum(
        int(_as_bool(record.get("plan_ir_present"), False))
        for record in task_records
    )
    if plan_ir_present_count == 0:
        plan_ir_present_count = _as_int(
            aggregate_workflow_features.get("plan_ir_present_count"),
            0,
        )
    agent_runtime_contract_present_count = sum(
        int(_as_bool(record.get("agent_runtime_contract_present"), False))
        for record in task_records
    )
    if agent_runtime_contract_present_count == 0:
        agent_runtime_contract_present_count = _as_int(
            aggregate_workflow_features.get("agent_runtime_contract_present_count"),
            0,
        )
    split_accuracy = _split_accuracy(task_records)
    sdk_node_count = sum(_as_int(record.get("sdk_node_count"), 0) for record in task_records)
    aggregate_sdk_counts = aggregate_report.get("sdk_node_counts", {})
    if not isinstance(aggregate_sdk_counts, dict):
        aggregate_sdk_counts = {}
    if "total" in aggregate_sdk_counts:
        sdk_node_count = _as_int(aggregate_sdk_counts.get("total"), sdk_node_count)
    elif sdk_node_count == 0:
        sdk_node_count = _as_int(aggregate_report.get("sdk_node_count"), 0)
    strict_sdk_node_failure_count = sum(
        _as_int(record.get("strict_sdk_node_failure_count"), 0)
        for record in task_records
    )
    if "strict_failure_total" in aggregate_sdk_counts:
        strict_sdk_node_failure_count = _as_int(
            aggregate_sdk_counts.get("strict_failure_total"),
            strict_sdk_node_failure_count,
        )
    elif strict_sdk_node_failure_count == 0:
        strict_sdk_node_failure_count = _as_int(
            aggregate_report.get("strict_sdk_node_failure_count"),
            0,
        )
    sdk_nodes_by_name = Counter()
    sdk_nodes_by_backend = Counter()
    sdk_nodes_by_runtime_stage = Counter()
    sdk_recovered_after_error_count = sum(
        _as_int(record.get("sdk_recovered_after_error_count"), 0)
        for record in task_records
    )
    if "recovered_after_error_total" in aggregate_sdk_counts:
        sdk_recovered_after_error_count = _as_int(
            aggregate_sdk_counts.get("recovered_after_error_total"),
            sdk_recovered_after_error_count,
        )
    aggregate_operator_skills = aggregate_report.get("operator_skill_counts", {})
    if not isinstance(aggregate_operator_skills, dict):
        aggregate_operator_skills = {}
    operator_skill_count = sum(_as_int(record.get("operator_skill_count"), 0) for record in task_records)
    if operator_skill_count == 0:
        operator_skill_count = _as_int(
            aggregate_operator_skills.get("total"),
            _as_int(aggregate_report.get("operator_skill_count"), 0),
        )
    operator_skills_by_name = Counter(
        name
        for record in task_records
        for name in _as_str_list(record.get("operator_skills"))
    )
    operator_skills_by_source = Counter(
        str(skill.get("source") or "unknown")
        for record in task_records
        for skill in record.get("operator_skill_records", []) or []
        if isinstance(skill, dict)
    )
    if not operator_skills_by_source and isinstance(aggregate_operator_skills.get("by_source"), dict):
        operator_skills_by_source.update(
            {
                str(name): _as_int(count, 0)
                for name, count in aggregate_operator_skills["by_source"].items()
            }
        )
    operator_skills_by_capability = Counter(
        str(skill.get("capability") or "unknown")
        for record in task_records
        for skill in record.get("operator_skill_records", []) or []
        if isinstance(skill, dict)
    )
    if not operator_skills_by_capability and isinstance(aggregate_operator_skills.get("by_capability"), dict):
        operator_skills_by_capability.update(
            {
                str(name): _as_int(count, 0)
                for name, count in aggregate_operator_skills["by_capability"].items()
            }
        )
    operator_skills_by_matched_failure_code = Counter(
        str(code)
        for record in task_records
        for skill in record.get("operator_skill_records", []) or []
        if isinstance(skill, dict)
        for code in _as_str_list(skill.get("matched_failure_codes"))
    )
    if not operator_skills_by_matched_failure_code and isinstance(
        aggregate_operator_skills.get("by_matched_failure_code"),
        dict,
    ):
        operator_skills_by_matched_failure_code.update(
            {
                str(name): _as_int(count, 0)
                for name, count in aggregate_operator_skills["by_matched_failure_code"].items()
            }
        )
    aggregate_error_rules = aggregate_report.get("error_rule_counts", {})
    if not isinstance(aggregate_error_rules, dict):
        aggregate_error_rules = {}
    error_rule_count = sum(_as_int(record.get("error_rule_count"), 0) for record in task_records)
    if error_rule_count == 0:
        error_rule_count = _as_int(
            aggregate_error_rules.get("total"),
            _as_int(aggregate_report.get("error_rule_count"), 0),
        )
    error_rules_by_name = Counter(
        name
        for record in task_records
        for name in _as_str_list(record.get("error_rules"))
    )
    error_rules_by_source = Counter(
        str(rule.get("source") or "unknown")
        for record in task_records
        for rule in record.get("error_rule_records", []) or []
        if isinstance(rule, dict)
    )
    if not error_rules_by_source and isinstance(aggregate_error_rules.get("by_source"), dict):
        error_rules_by_source.update(
            {
                str(name): _as_int(count, 0)
                for name, count in aggregate_error_rules["by_source"].items()
            }
        )
    error_rules_by_capability = Counter(
        str(rule.get("capability") or "unknown")
        for record in task_records
        for rule in record.get("error_rule_records", []) or []
        if isinstance(rule, dict)
    )
    if not error_rules_by_capability and isinstance(aggregate_error_rules.get("by_capability"), dict):
        error_rules_by_capability.update(
            {
                str(name): _as_int(count, 0)
                for name, count in aggregate_error_rules["by_capability"].items()
            }
        )
    error_rules_by_matched_failure_code = Counter(
        str(code)
        for record in task_records
        for rule in record.get("error_rule_records", []) or []
        if isinstance(rule, dict)
        for code in _as_str_list(rule.get("matched_failure_codes"))
    )
    if not error_rules_by_matched_failure_code and isinstance(
        aggregate_error_rules.get("by_matched_failure_code"),
        dict,
    ):
        error_rules_by_matched_failure_code.update(
            {
                str(name): _as_int(count, 0)
                for name, count in aggregate_error_rules["by_matched_failure_code"].items()
            }
        )
    for record in task_records:
        for node in record.get("sdk_nodes", []) or []:
            if not isinstance(node, dict):
                continue
            sdk_nodes_by_name[str(node.get("node") or "unknown")] += 1
            sdk_nodes_by_backend[str(node.get("backend") or "unknown")] += 1
            sdk_nodes_by_runtime_stage[str(node.get("runtime_stage") or "unknown")] += 1
    if not sdk_nodes_by_name and isinstance(aggregate_sdk_counts.get("by_node"), dict):
        sdk_nodes_by_name.update(
            {str(name): _as_int(count, 0) for name, count in aggregate_sdk_counts["by_node"].items()}
        )
    if not sdk_nodes_by_backend and isinstance(aggregate_sdk_counts.get("by_backend"), dict):
        sdk_nodes_by_backend.update(
            {str(name): _as_int(count, 0) for name, count in aggregate_sdk_counts["by_backend"].items()}
        )
    if not sdk_nodes_by_runtime_stage and isinstance(aggregate_sdk_counts.get("by_runtime_stage"), dict):
        sdk_nodes_by_runtime_stage.update(
            {
                str(name): _as_int(count, 0)
                for name, count in aggregate_sdk_counts["by_runtime_stage"].items()
            }
        )
    tasks_with_sdk_nodes = sum(int(_as_int(record.get("sdk_node_count"), 0) > 0) for record in task_records)
    if "tasks_with_sdk_nodes" in aggregate_sdk_counts:
        tasks_with_sdk_nodes = _as_int(aggregate_sdk_counts.get("tasks_with_sdk_nodes"), tasks_with_sdk_nodes)
    tasks_with_recovered_after_error = sum(
        int(_as_int(record.get("sdk_recovered_after_error_count"), 0) > 0)
        for record in task_records
    )
    if "tasks_with_recovered_after_error" in aggregate_sdk_counts:
        tasks_with_recovered_after_error = _as_int(
            aggregate_sdk_counts.get("tasks_with_recovered_after_error"),
            tasks_with_recovered_after_error,
        )
    tasks_with_strict_sdk_failures = sum(
        int(_as_int(record.get("strict_sdk_node_failure_count"), 0) > 0)
        for record in task_records
    )
    if "tasks_with_strict_sdk_failures" in aggregate_sdk_counts:
        tasks_with_strict_sdk_failures = _as_int(
            aggregate_sdk_counts.get("tasks_with_strict_sdk_failures"),
            tasks_with_strict_sdk_failures,
        )

    public_validator_ran_count = sum(int(record["public_validator_ran"]) for record in task_records)
    aggregate_validator_coverage = aggregate_report.get("validator_check_coverage", {})
    if not isinstance(aggregate_validator_coverage, dict):
        aggregate_validator_coverage = {}
    if public_validator_ran_count == 0:
        public_validator_ran_count = _as_int(
            aggregate_validator_coverage.get("public_validator_ran_count"),
            _as_int(aggregate_report.get("public_validator_count"), 0),
        )
    public_validator_contract_check_count = sum(
        int(record["public_validator_contract_checks"]) for record in task_records
    )
    if public_validator_contract_check_count == 0:
        public_validator_contract_check_count = _as_int(
            aggregate_validator_coverage.get("contract_check_count"),
            _as_int(aggregate_report.get("public_validator_contract_check_count"), 0),
        )
    if not validator_check_names and isinstance(aggregate_validator_coverage.get("check_name_counts"), dict):
        validator_check_names.update(
            {
                str(name): _as_int(count, 0)
                for name, count in aggregate_validator_coverage["check_name_counts"].items()
            }
        )
    official_score_visible_count = sum(
        int(record["official_score_visible_to_agent_state"]) for record in task_records
    )
    if official_score_visible_count == 0:
        official_score_visible_count = _as_int(aggregate_report.get("official_score_visible_count"), 0)
    official_score_driven_repair_count = sum(
        int(record["official_score_driven_repair"]) for record in task_records
    )
    if official_score_driven_repair_count == 0:
        official_score_driven_repair_count = _as_int(
            aggregate_report.get("official_score_driven_repair_count"),
            0,
        )
    aggregate_repair_governance = aggregate_report.get("repair_governance", {})
    if not isinstance(aggregate_repair_governance, dict):
        aggregate_repair_governance = {}
    records_have_repair_governance = any(
        any(
            key in record
            for key in (
                "repair_attempt_count",
                "public_repair_signal_present",
                "runtime_error_repair_signal",
                "bounded_repair_policy_satisfied",
            )
        )
        for record in task_records
    )
    repair_attempt_total = sum(_as_int(record.get("repair_attempt_count"), 0) for record in task_records)
    max_repair_attempts_observed = max(
        [_as_int(record.get("max_repair_attempts"), 0) for record in task_records] or [0]
    )
    public_repair_signal_count = sum(
        int(_as_bool(record.get("public_repair_signal_present"), False))
        for record in task_records
    )
    runtime_error_repair_signal_count = sum(
        int(_as_bool(record.get("runtime_error_repair_signal"), False))
        for record in task_records
    )
    bounded_repair_policy_satisfied_count = sum(
        int(_as_bool(record.get("bounded_repair_policy_satisfied"), False))
        for record in task_records
    )
    bounded_repair_policy_violation_count = sum(
        int(
            "bounded_repair_policy_satisfied" in record
            and not _as_bool(record.get("bounded_repair_policy_satisfied"), False)
        )
        for record in task_records
    )
    if not records_have_repair_governance and aggregate_repair_governance:
        repair_attempt_total = _as_int(aggregate_repair_governance.get("repair_attempt_total"), 0)
        max_repair_attempts_observed = _as_int(
            aggregate_repair_governance.get("max_repair_attempts_observed"),
            0,
        )
        public_repair_signal_count = _as_int(
            aggregate_repair_governance.get("public_repair_signal_count"),
            0,
        )
        runtime_error_repair_signal_count = _as_int(
            aggregate_repair_governance.get("runtime_error_repair_signal_count"),
            0,
        )
        bounded_repair_policy_satisfied_count = _as_int(
            aggregate_repair_governance.get("bounded_repair_policy_satisfied_count"),
            0,
        )
        bounded_repair_policy_violation_count = _as_int(
            aggregate_repair_governance.get("bounded_repair_policy_violation_count"),
            0,
        )
    trusted_audit_status_counts = Counter(
        str(record.get("trusted_audit_status") or "missing")
        for record in task_records
    )
    trusted_audit_fail_count = sum(
        _as_int(record.get("trusted_audit_fail_count"), 0)
        for record in task_records
    )
    trusted_audit_warn_count = sum(
        _as_int(record.get("trusted_audit_warn_count"), 0)
        for record in task_records
    )
    trusted_audit_issue_codes = Counter(
        code
        for record in task_records
        for code in _as_str_list(record.get("trusted_audit_issue_codes"))
    )

    load_errors = [
        {"path": item["relative_path"], "error": item["load_error"]}
        for item in discovered
        if item.get("load_error")
    ]
    warnings = []
    if not aggregate_summaries:
        warnings.append("No aggregate run_summary.json with records/task_count was found.")
    if not task_summaries:
        warnings.append("No per-task attribution run_summary.json files were found; using aggregate records only.")
    declared_task_count = aggregate_report.get("task_count")
    if declared_task_count is not None and _as_int(declared_task_count, task_count) != task_count:
        warnings.append(
            f"Aggregate declared task_count={declared_task_count}, but {task_count} records were summarized."
        )

    report = {
        "schema_version": "p0.experiment_summary.v1",
        "outcomes_dir": str(root),
        "record_source": record_source,
        "run_summary_files_scanned": len(discovered),
        "aggregate_summary_count": len(aggregate_summaries),
        "per_task_summary_count": len(task_summaries),
        "aggregate_summary_path": aggregate_summary["relative_path"] if aggregate_summary else None,
        "aggregate_declared_task_count": declared_task_count,
        "split_manifest_path": split_manifest_path,
        "split_annotation": split_annotation,
        "experiment_plan": aggregate_report.get("experiment_plan"),
        "experiment_run_id": aggregate_report.get("experiment_run_id"),
        "workflow_presets": sorted(
            {
                str(record.get("workflow_preset"))
                for record in task_records
                if record.get("workflow_preset")
            }
        ),
        "task_count": task_count,
        "accuracy": {
            "raw_correct_count": raw_correct_count,
            "raw_accuracy": _ratio(raw_correct_count, task_count),
            "trusted_eligible_count": trusted_eligible_count,
            "trusted_correct_count": trusted_correct_count,
            "trusted_accuracy": _ratio(trusted_correct_count, task_count),
            "agent_only_eligible_count": agent_only_eligible_count,
            "agent_only_correct_count": agent_only_correct_count,
            "agent_only_accuracy": _ratio(agent_only_correct_count, task_count),
            "agent_only_accuracy_on_agent_denominator": _ratio(
                agent_only_correct_count,
                agent_only_eligible_count,
            ),
            "avg_score": sum(scores) / task_count if task_count else 0.0,
            "total_execution_time_sec": total_execution_time_sec,
            "avg_execution_time_sec": _ratio_float(total_execution_time_sec, task_count),
            "total_sdk_cost_usd": total_sdk_cost_usd,
            "avg_sdk_cost_usd": _ratio_float(total_sdk_cost_usd, task_count),
        },
        "billed_accuracy": {
            "billed_sample_count": billed_count,
            "billed_raw_correct_count": billed_raw_correct_count,
            "billed_raw_accuracy": _ratio(billed_raw_correct_count, billed_count),
            "billed_trusted_correct_count": billed_trusted_correct_count,
            "billed_trusted_accuracy": _ratio(billed_trusted_correct_count, billed_count),
            "billed_agent_only_correct_count": billed_agent_only_correct_count,
            "billed_agent_only_accuracy": _ratio(billed_agent_only_correct_count, billed_count),
            "billed_total_sdk_cost_usd": sum(
                _as_float(record.get("sdk_cost_usd"), 0.0) for record in billed_records
            ),
            "billed_avg_sdk_cost_usd": _ratio_float(
                sum(_as_float(record.get("sdk_cost_usd"), 0.0) for record in billed_records),
                billed_count,
            ),
            "billed_avg_execution_time_sec": _ratio_float(
                sum(_as_float(record.get("execution_time_sec"), 0.0) for record in billed_records),
                billed_count,
            ),
        },
        "artifact_diff_coverage": {
            "present_count": artifact_diff_present_count,
            "present_rate": _ratio(artifact_diff_present_count, task_count),
            "output_file_total": output_file_total,
            "output_tabular_total": output_tabular_total,
            "output_read_error_total": output_read_error_total,
            "output_empty_total": output_empty_total,
            "zero_output_file_count": zero_output_file_count,
            "total_output_rows": total_output_rows,
            "avg_output_rows_per_task": _ratio_float(total_output_rows, task_count),
            "output_file_name_counts": dict(sorted(output_file_name_counts.items())),
        },
        "reproducibility_coverage": {
            "full_reproducibility_count": full_reproducibility_count,
            "full_reproducibility_rate": _ratio(full_reproducibility_count, task_count),
            "field_counts": dict(sorted(reproducibility_counts.items())),
            "field_rates": {
                field: _ratio(count, task_count)
                for field, count in sorted(reproducibility_counts.items())
            },
            "experiment_run_id_present_count": experiment_run_id_present_count,
            "experiment_plan_hash_present_count": experiment_plan_hash_present_count,
            "split_manifest_hash_present_count": split_manifest_hash_present_count,
        },
        "workflow_feature_coverage": {
            "enabled_counts": dict(sorted(workflow_feature_enabled_counts.items())),
            "enabled_rates": {
                name: _ratio(count, task_count)
                for name, count in sorted(workflow_feature_enabled_counts.items())
            },
            "stage_counts": dict(sorted(workflow_feature_stage_counts.items())),
            "source_counts": dict(sorted(workflow_feature_source_counts.items())),
            "grounding_contract_present_count": grounding_contract_present_count,
            "grounding_contract_present_rate": _ratio(grounding_contract_present_count, task_count),
            "intent_contract_recovered_count": intent_contract_recovered_count,
            "intent_contract_recovered_rate": _ratio(intent_contract_recovered_count, task_count),
            "intent_contract_missing_field_counts": dict(
                sorted(intent_contract_missing_field_counts.items())
            ),
            "plan_ir_present_count": plan_ir_present_count,
            "plan_ir_present_rate": _ratio(plan_ir_present_count, task_count),
            "agent_runtime_contract_present_count": agent_runtime_contract_present_count,
            "agent_runtime_contract_present_rate": _ratio(
                agent_runtime_contract_present_count,
                task_count,
            ),
        },
        "split_accuracy": split_accuracy,
        "public_failure_code_distribution": dict(sorted(failure_codes.items())),
        "public_failure_category_distribution": categorize_failure_counts(dict(failure_codes)),
        "public_failure_taxonomy": explain_failure_distribution(dict(failure_codes)),
        "validator_check_coverage": {
            "public_validator_ran_count": public_validator_ran_count,
            "public_validator_ran_rate": _ratio(public_validator_ran_count, task_count),
            "contract_check_count": public_validator_contract_check_count,
            "contract_check_rate": _ratio(public_validator_contract_check_count, task_count),
            "check_name_counts": dict(sorted(validator_check_names.items())),
            "check_name_coverage": {
                name: _ratio(count, task_count)
                for name, count in sorted(validator_check_names.items())
            },
        },
        "sdk_node_counts": {
            "total": sdk_node_count,
            "strict_failure_total": strict_sdk_node_failure_count,
            "recovered_after_error_total": sdk_recovered_after_error_count,
            "tasks_with_sdk_nodes": tasks_with_sdk_nodes,
            "tasks_with_recovered_after_error": tasks_with_recovered_after_error,
            "tasks_with_strict_sdk_failures": tasks_with_strict_sdk_failures,
            "avg_per_task": sdk_node_count / task_count if task_count else 0.0,
            "by_node": dict(sorted(sdk_nodes_by_name.items())),
            "by_backend": dict(sorted(sdk_nodes_by_backend.items())),
            "by_runtime_stage": dict(sorted(sdk_nodes_by_runtime_stage.items())),
        },
        "operator_skill_counts": {
            "total": operator_skill_count,
            "tasks_with_operator_skills": sum(
                int(_as_int(record.get("operator_skill_count"), 0) > 0)
                for record in task_records
            ),
            "avg_per_task": operator_skill_count / task_count if task_count else 0.0,
            "by_name": dict(sorted(operator_skills_by_name.items())),
            "by_source": dict(sorted(operator_skills_by_source.items())),
            "by_capability": dict(sorted(operator_skills_by_capability.items())),
            "by_matched_failure_code": dict(sorted(operator_skills_by_matched_failure_code.items())),
        },
        "error_rule_counts": {
            "total": error_rule_count,
            "tasks_with_error_rules": sum(
                int(_as_int(record.get("error_rule_count"), 0) > 0)
                for record in task_records
            ),
            "avg_per_task": error_rule_count / task_count if task_count else 0.0,
            "by_name": dict(sorted(error_rules_by_name.items())),
            "by_source": dict(sorted(error_rules_by_source.items())),
            "by_capability": dict(sorted(error_rules_by_capability.items())),
            "by_matched_failure_code": dict(sorted(error_rules_by_matched_failure_code.items())),
        },
        "official_score_counts": {
            "visible_to_agent_state_count": official_score_visible_count,
            "driven_repair_count": official_score_driven_repair_count,
        },
        "repair_governance": {
            "repair_attempt_total": repair_attempt_total,
            "avg_repair_attempts_per_task": _ratio_float(repair_attempt_total, task_count),
            "max_repair_attempts_observed": max_repair_attempts_observed,
            "public_repair_signal_count": public_repair_signal_count,
            "public_repair_signal_rate": _ratio(public_repair_signal_count, task_count),
            "runtime_error_repair_signal_count": runtime_error_repair_signal_count,
            "bounded_repair_policy_satisfied_count": bounded_repair_policy_satisfied_count,
            "bounded_repair_policy_satisfied_rate": _ratio(
                bounded_repair_policy_satisfied_count,
                task_count,
            ),
            "bounded_repair_policy_violation_count": bounded_repair_policy_violation_count,
        },
        "trusted_run_audit": {
            "audited_task_count": sum(
                count
                for status, count in trusted_audit_status_counts.items()
                if status != "missing"
            ),
            "pass_count": trusted_audit_status_counts.get("pass", 0),
            "warn_count": trusted_audit_status_counts.get("warn", 0),
            "fail_count": trusted_audit_status_counts.get("fail", 0),
            "status_counts": dict(sorted(trusted_audit_status_counts.items())),
            "issue_fail_count": trusted_audit_fail_count,
            "issue_warn_count": trusted_audit_warn_count,
            "issue_code_counts": dict(sorted(trusted_audit_issue_codes.items())),
        },
        "records": task_records,
        "load_errors": load_errors,
        "warnings": warnings,
    }
    return report


def _ratio(numerator: int, denominator: int) -> float:
    return numerator / denominator if denominator else 0.0


def _split_accuracy(records: list[dict[str, Any]]) -> dict[str, Any]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for record in records:
        split = record.get("split")
        if not split:
            continue
        grouped.setdefault(str(split), []).append(record)
    result: dict[str, Any] = {}
    for split, items in sorted(grouped.items()):
        total = len(items)
        raw_correct = sum(int(item.get("raw_correct_999", False)) for item in items)
        trusted_correct = sum(int(item.get("trusted_correct", False)) for item in items)
        agent_only_correct = sum(int(item.get("agent_only_correct", False)) for item in items)
        result[split] = {
            "task_count": total,
            "raw_correct_count": raw_correct,
            "raw_accuracy": _ratio(raw_correct, total),
            "trusted_correct_count": trusted_correct,
            "trusted_accuracy": _ratio(trusted_correct, total),
            "agent_only_correct_count": agent_only_correct,
            "agent_only_accuracy": _ratio(agent_only_correct, total),
        }
    return result


def _load_split_lookup(split_manifest_path: str | Path | None) -> dict[str, dict[str, Any]]:
    if not split_manifest_path:
        return {}
    path = Path(split_manifest_path)
    data = json.loads(path.read_text(encoding="utf-8"))
    lookup = {}
    for record in data.get("records", []) or []:
        if isinstance(record, dict) and record.get("task_id"):
            for key in _task_lookup_keys(str(record["task_id"])):
                lookup.setdefault(key, record)
    return lookup


def _annotate_records_with_splits(
    records: list[dict[str, Any]],
    split_lookup: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    matched = 0
    unmatched: list[str] = []
    for record in records:
        task = str(record.get("task", ""))
        split_record = None
        for key in _task_lookup_keys(task):
            split_record = split_lookup.get(key)
            if split_record:
                break
        if not split_record:
            unmatched.append(task)
            continue
        record["split"] = split_record.get("split")
        record["fold"] = split_record.get("fold")
        matched += 1
    return {
        "matched_count": matched,
        "unmatched_count": len(unmatched),
        "unmatched_tasks": unmatched[:20],
    }


def _task_lookup_keys(task: str) -> list[str]:
    value = str(task).strip()
    keys = [value]
    for separator in ("_", "-", " "):
        if separator in value:
            prefix = value.split(separator, 1)[0]
            if prefix:
                keys.append(prefix)
    return list(dict.fromkeys(keys))


def _ratio_float(numerator: float, denominator: int) -> float:
    return numerator / denominator if denominator else 0.0


def _sum_sdk_cost(sdk_nodes: Any) -> float:
    if not isinstance(sdk_nodes, Iterable) or isinstance(sdk_nodes, (str, bytes)):
        return 0.0
    return sum(
        _as_float(item.get("total_cost_usd"), 0.0)
        for item in sdk_nodes
        if isinstance(item, dict)
    )


def _dedupe_sdk_nodes(sdk_nodes: Any) -> list[dict[str, Any]]:
    if not isinstance(sdk_nodes, list):
        return []
    unique: list[dict[str, Any]] = []
    seen = set()
    for item in sdk_nodes:
        if not isinstance(item, dict):
            continue
        key = (
            item.get("node"),
            item.get("backend"),
            item.get("runtime_stage"),
            item.get("runtime_schema_version"),
            item.get("ok"),
            item.get("duration_sec"),
            item.get("model"),
            item.get("error"),
        )
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)
    return unique


def _artifact_shape_from_diff(artifact_diff: Any) -> dict[str, Any]:
    if not isinstance(artifact_diff, dict):
        return {
            "output_file_count": 0,
            "output_tabular_count": 0,
            "output_read_error_count": 0,
            "output_empty_count": 0,
            "total_output_rows": 0,
            "output_file_names": [],
            "output_artifact_shapes": [],
        }

    summary = artifact_diff.get("summary", {}) if isinstance(artifact_diff.get("summary"), dict) else {}
    outputs = artifact_diff.get("outputs", []) if isinstance(artifact_diff.get("outputs"), list) else []
    output_shapes = []
    for output in outputs:
        if not isinstance(output, dict):
            continue
        output_shapes.append(
            {
                "name": output.get("name"),
                "row_count": _as_int(output.get("row_count"), 0),
                "column_count": _as_int(output.get("column_count"), 0),
                "empty": _as_bool(output.get("empty"), False),
                "read_error": str(output.get("read_error") or ""),
                "columns": _as_str_list(output.get("columns"))[:30],
            }
        )
    return {
        "output_file_count": len(outputs),
        "output_tabular_count": _as_int(summary.get("output_tabular_count"), 0),
        "output_read_error_count": _as_int(summary.get("output_read_error_count"), 0),
        "output_empty_count": _as_int(summary.get("output_empty_count"), 0),
        "total_output_rows": _as_int(summary.get("total_output_rows"), 0),
        "output_file_names": _as_str_list(summary.get("output_file_names")),
        "output_artifact_shapes": output_shapes,
    }


def _artifact_hash_matches(path: str, expected_hash: str, summary_dir: Path) -> bool:
    item = _resolve_artifact_path(path, summary_dir)
    if not item.is_file() or not expected_hash:
        return False
    digest = hashlib.sha256()
    with item.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest() == expected_hash


def _resolve_artifact_path(path: str, summary_dir: Path) -> Path:
    item = Path(path)
    if item.is_absolute() or item.is_file():
        return item
    return summary_dir / item


def _trusted_audit_for_summary(path: Path) -> dict[str, Any]:
    try:
        return audit_run_summary(path)
    except Exception as exc:
        return {
            "status": "fail",
            "issue_counts": {"fail": 1, "warn": 0},
            "issues": [
                {
                    "severity": "fail",
                    "code": "TRUSTED_AUDIT_ERROR",
                    "message": repr(exc),
                }
            ],
        }


def _operator_skill_names(skills: Any) -> list[str]:
    if not isinstance(skills, Iterable) or isinstance(skills, (str, bytes)):
        return []
    names = []
    for skill in skills:
        if isinstance(skill, dict) and skill.get("name"):
            names.append(str(skill["name"]))
        elif isinstance(skill, str) and skill:
            names.append(skill)
    return names


def _operator_skill_records(skills: Any) -> list[dict[str, Any]]:
    if not isinstance(skills, Iterable) or isinstance(skills, (str, bytes)):
        return []
    records: list[dict[str, Any]] = []
    for skill in skills:
        if isinstance(skill, dict):
            records.append(
                {
                    "name": str(skill.get("name") or ""),
                    "source": str(skill.get("source") or "unknown"),
                    "capability": str(skill.get("capability") or "unknown"),
                    "match_score": _as_int(skill.get("match_score"), 0),
                    "matched_failure_codes": _as_str_list(skill.get("matched_failure_codes")),
                    "preconditions": _as_str_list(skill.get("preconditions")),
                    "postconditions": _as_str_list(skill.get("postconditions")),
                    "forbidden_when": _as_str_list(skill.get("forbidden_when")),
                }
            )
    return records


def _error_rule_names(rules: Any) -> list[str]:
    if not isinstance(rules, Iterable) or isinstance(rules, (str, bytes)):
        return []
    names = []
    for rule in rules:
        if isinstance(rule, dict) and rule.get("name"):
            names.append(str(rule["name"]))
        elif isinstance(rule, str) and rule:
            names.append(rule)
    return names


def _error_rule_records(rules: Any) -> list[dict[str, Any]]:
    if not isinstance(rules, Iterable) or isinstance(rules, (str, bytes)):
        return []
    records: list[dict[str, Any]] = []
    for rule in rules:
        if isinstance(rule, dict):
            records.append(
                {
                    "name": str(rule.get("name") or ""),
                    "source": str(rule.get("source") or "unknown"),
                    "capability": str(rule.get("capability") or "unknown"),
                    "match_score": _as_int(rule.get("match_score"), 0),
                    "matched_failure_codes": _as_str_list(rule.get("matched_failure_codes")),
                    "public_contract_only": _as_bool(rule.get("public_contract_only"), False),
                }
            )
    return records


def _as_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    return bool(value)


def _as_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if not isinstance(value, Iterable):
        return []
    return [str(item) for item in value if item is not None]


def _relative_path(path: Path, root: Path) -> str:
    try:
        return str(path.relative_to(root))
    except ValueError:
        return str(path)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Summarize existing processing run_summary.json files under an outcomes directory.",
    )
    parser.add_argument("outcomes_dir", help="Outcomes root directory to scan.")
    parser.add_argument("--split-manifest", help="Optional split manifest JSON for split-level accuracy.")
    parser.add_argument(
        "--format",
        choices=["json", "markdown", "csv"],
        default="json",
        help="Output format. CSV writes one row per task record.",
    )
    parser.add_argument("--output", help="Optional output file path.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    report = build_experiment_summary(args.outcomes_dir, split_manifest_path=args.split_manifest)
    if args.output:
        output_path = Path(args.output)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with output_path.open("w", encoding="utf-8", newline="") as handle:
            _write_report(report, args.format, handle)
    else:
        _write_report(report, args.format, sys.stdout)
    return 0


def _write_report(report: dict[str, Any], output_format: str, handle: TextIO) -> None:
    if output_format == "json":
        handle.write(json.dumps(report, indent=2, ensure_ascii=False, default=str))
        handle.write("\n")
    elif output_format == "markdown":
        handle.write(_format_markdown(report))
    elif output_format == "csv":
        _write_records_csv(report, handle)
    else:
        raise ValueError(f"Unsupported output format: {output_format}")


def _format_markdown(report: dict[str, Any]) -> str:
    accuracy = report.get("accuracy", {}) or {}
    billed = report.get("billed_accuracy", {}) or {}
    official = report.get("official_score_counts", {}) or {}
    sdk = report.get("sdk_node_counts", {}) or {}
    skills = report.get("operator_skill_counts", {}) or {}
    error_rules = report.get("error_rule_counts", {}) or {}
    split_annotation = report.get("split_annotation", {}) or {}
    workflow_features = report.get("workflow_feature_coverage", {}) or {}
    artifacts = report.get("artifact_diff_coverage", {}) or {}

    lines = [
        "| Metric | Value |",
        "| --- | ---: |",
        f"| Task count | {_as_int(report.get('task_count'), 0)} |",
        f"| Raw accuracy | {_format_count_ratio(accuracy.get('raw_correct_count'), report.get('task_count'), accuracy.get('raw_accuracy'))} |",
        f"| Trusted accuracy | {_format_count_ratio(accuracy.get('trusted_correct_count'), report.get('task_count'), accuracy.get('trusted_accuracy'))} |",
        f"| Agent-only accuracy | {_format_count_ratio(accuracy.get('agent_only_correct_count'), report.get('task_count'), accuracy.get('agent_only_accuracy'))} |",
        f"| Avg score | {_format_number(accuracy.get('avg_score'))} |",
        f"| Avg time | {_format_number(accuracy.get('avg_execution_time_sec'))} sec |",
        f"| Avg SDK cost | ${_format_number(accuracy.get('avg_sdk_cost_usd'), 4)} |",
        f"| SDK node count | {_as_int(sdk.get('total'), 0)} |",
        f"| Strict SDK node failures | {_as_int(sdk.get('strict_failure_total'), 0)} |",
        f"| Grounding contracts | {_as_int(workflow_features.get('grounding_contract_present_count'), 0)} |",
        f"| Intent contract recoveries | {_as_int(workflow_features.get('intent_contract_recovered_count'), 0)} |",
        f"| PlanIR present | {_as_int(workflow_features.get('plan_ir_present_count'), 0)} |",
        f"| Agent runtime contracts | {_as_int(workflow_features.get('agent_runtime_contract_present_count'), 0)} |",
        f"| Output files | {_as_int(artifacts.get('output_file_total'), 0)} |",
        f"| Zero-output tasks | {_as_int(artifacts.get('zero_output_file_count'), 0)} |",
        f"| Total output rows | {_as_int(artifacts.get('total_output_rows'), 0)} |",
        f"| Operator skill count | {_as_int(skills.get('total'), 0)} |",
        f"| Error rule count | {_as_int(error_rules.get('total'), 0)} |",
        f"| Split matched tasks | {_as_int(split_annotation.get('matched_count'), 0)} |",
        f"| Split unmatched tasks | {_as_int(split_annotation.get('unmatched_count'), 0)} |",
        f"| Official score visible to agent | {_as_int(official.get('visible_to_agent_state_count'), 0)} |",
        f"| Official score driven repair | {_as_int(official.get('driven_repair_count'), 0)} |",
        "",
        "| Billed Metric | Value |",
        "| --- | ---: |",
        f"| Billed samples | {_as_int(billed.get('billed_sample_count'), 0)} |",
        f"| Billed raw accuracy | {_format_count_ratio(billed.get('billed_raw_correct_count'), billed.get('billed_sample_count'), billed.get('billed_raw_accuracy'))} |",
        f"| Billed trusted accuracy | {_format_count_ratio(billed.get('billed_trusted_correct_count'), billed.get('billed_sample_count'), billed.get('billed_trusted_accuracy'))} |",
        f"| Billed agent-only accuracy | {_format_count_ratio(billed.get('billed_agent_only_correct_count'), billed.get('billed_sample_count'), billed.get('billed_agent_only_accuracy'))} |",
        f"| Billed avg SDK cost | ${_format_number(billed.get('billed_avg_sdk_cost_usd'), 4)} |",
        f"| Billed avg time | {_format_number(billed.get('billed_avg_execution_time_sec'))} sec |",
        "",
    ]

    failures = report.get("public_failure_code_distribution", {}) or {}
    if failures:
        lines.extend(["| Public Failure Code | Count |", "| --- | ---: |"])
        for code, count in sorted(failures.items()):
            lines.append(f"| {code} | {count} |")
        lines.append("")
    failure_categories = report.get("public_failure_category_distribution", {}) or {}
    if failure_categories:
        lines.extend(["| Public Failure Category | Count |", "| --- | ---: |"])
        for category, count in sorted(failure_categories.items()):
            lines.append(f"| {category} | {count} |")
        lines.append("")
    skill_sources = skills.get("by_source", {}) or {}
    skill_capabilities = skills.get("by_capability", {}) or {}
    if skill_sources or skill_capabilities:
        lines.extend(["| Operator Skill Attribution | Count |", "| --- | ---: |"])
        for source, count in sorted(skill_sources.items()):
            lines.append(f"| source:{source} | {count} |")
        for capability, count in sorted(skill_capabilities.items()):
            lines.append(f"| capability:{capability} | {count} |")
        lines.append("")
    rule_sources = error_rules.get("by_source", {}) or {}
    rule_capabilities = error_rules.get("by_capability", {}) or {}
    if rule_sources or rule_capabilities:
        lines.extend(["| Error Rule Attribution | Count |", "| --- | ---: |"])
        for source, count in sorted(rule_sources.items()):
            lines.append(f"| source:{source} | {count} |")
        for capability, count in sorted(rule_capabilities.items()):
            lines.append(f"| capability:{capability} | {count} |")
        lines.append("")
    split_accuracy = report.get("split_accuracy", {}) or {}
    if split_accuracy:
        lines.extend(["| Split | Raw Acc | Trusted Acc | Agent-only Acc |", "| --- | ---: | ---: | ---: |"])
        for split, metrics in sorted(split_accuracy.items()):
            total = metrics.get("task_count")
            lines.append(
                "| {split} | {raw} | {trusted} | {agent} |".format(
                    split=split,
                    raw=_format_count_ratio(metrics.get("raw_correct_count"), total, metrics.get("raw_accuracy")),
                    trusted=_format_count_ratio(
                        metrics.get("trusted_correct_count"), total, metrics.get("trusted_accuracy")
                    ),
                    agent=_format_count_ratio(
                        metrics.get("agent_only_correct_count"), total, metrics.get("agent_only_accuracy")
                    ),
                )
            )
        lines.append("")
    return "\n".join(lines)


def _write_records_csv(report: dict[str, Any], handle: TextIO) -> None:
    fieldnames = [
        "task",
        "model",
        "workflow_preset",
        "strict_claude_sdk_nodes",
        "split",
        "fold",
        "score",
        "success",
        "execution_time_sec",
        "sdk_cost_usd",
        "has_billing",
        "artifact_diff_present",
        "output_file_count",
        "output_tabular_count",
        "output_read_error_count",
        "output_empty_count",
        "total_output_rows",
        "output_file_names",
        "output_artifact_hash_verified",
        "trajectory_hash_verified",
        "raw_correct_999",
        "trusted_eligible",
        "trusted_correct",
        "agent_only_eligible",
        "agent_only_correct",
        "sdk_node_count",
        "strict_sdk_node_failure_count",
        "operator_skill_count",
        "operator_skills",
        "error_rule_count",
        "error_rules",
        "public_validator_ran",
        "public_validator_contract_checks",
        "repair_attempt_count",
        "max_repair_attempts",
        "public_repair_signal_present",
        "runtime_error_repair_signal",
        "bounded_repair_policy_satisfied",
        "official_score_visible_to_agent_state",
        "official_score_driven_repair",
        "public_failure_codes",
        "run_summary_path",
    ]
    writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="ignore")
    writer.writeheader()
    for record in report.get("records", []) or []:
        row = dict(record)
        row["public_failure_codes"] = ";".join(_as_str_list(record.get("public_failure_codes")))
        row["operator_skills"] = ";".join(_as_str_list(record.get("operator_skills")))
        row["error_rules"] = ";".join(_as_str_list(record.get("error_rules")))
        row["output_file_names"] = ";".join(_as_str_list(record.get("output_file_names")))
        writer.writerow(row)


def _format_count_ratio(count: Any, total: Any, ratio: Any) -> str:
    return f"{_as_int(count, 0)}/{_as_int(total, 0)} = {_format_percent(ratio)}"


def _format_percent(value: Any) -> str:
    return f"{_as_float(value, 0.0) * 100:.2f}%"


def _format_number(value: Any, digits: int = 2) -> str:
    return f"{_as_float(value, 0.0):.{digits}f}"


if __name__ == "__main__":
    raise SystemExit(main())
