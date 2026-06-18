from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path
from typing import Any, TextIO

from tableflows.processing.experiment_summary import build_experiment_summary


def build_ablation_report(
    *,
    outcomes_dirs: list[str | Path] | None = None,
    plan_path: str | Path | None = None,
    outcomes_root: str | Path = "outcomes",
    split_manifest_path: str | Path | None = None,
) -> dict[str, Any]:
    plan = _load_plan(plan_path)
    dirs = _resolve_outcomes_dirs(outcomes_dirs or [], plan, outcomes_root)
    rows = []
    load_errors = []
    for entry in dirs:
        path = Path(entry["outcomes_dir"])
        try:
            summary = build_experiment_summary(
                path,
                split_manifest_path=split_manifest_path or entry.get("split_manifest"),
            )
        except Exception as exc:
            load_errors.append({"outcomes_dir": str(path), "error": repr(exc), **entry})
            continue
        row = _row_from_summary(summary, entry)
        if int(row.get("task_count") or 0) <= 0:
            load_errors.append(
                {
                    "outcomes_dir": str(path),
                    "error": "No real task records were found in outcomes_dir.",
                    **entry,
                }
            )
            continue
        rows.append(row)
    return {
        "schema_version": "p5.ablation_report.v1",
        "plan_path": str(plan_path) if plan_path else None,
        "outcomes_root": str(outcomes_root),
        "run_count": len(rows),
        "load_error_count": len(load_errors),
        "rows": rows,
        "load_errors": load_errors,
        "guardrails": {
            "offline_summary_only": True,
            "model_calls_performed": False,
            "reads_hidden_or_evaluator_feedback": False,
            "reads_eval_or_answer_files": False,
        },
    }


def _load_plan(plan_path: str | Path | None) -> dict[str, Any]:
    if not plan_path:
        return {}
    return json.loads(Path(plan_path).read_text(encoding="utf-8"))


def _resolve_outcomes_dirs(
    outcomes_dirs: list[str | Path],
    plan: dict[str, Any],
    outcomes_root: str | Path,
) -> list[dict[str, Any]]:
    entries = [
        {"outcomes_dir": str(path)}
        for path in outcomes_dirs
    ]
    if entries or not plan:
        return entries
    root = Path(outcomes_root)
    for run in plan.get("runs", []) or []:
        if not isinstance(run, dict):
            continue
        output_path = str(run.get("output_path") or "")
        if not output_path:
            continue
        dataset_label = _slug_path_label(str(run.get("input_path") or run.get("dataset_name") or "dataset"))
        entries.append(
            {
                "outcomes_dir": str(root / f"{output_path}_{run.get('model')}_{dataset_label}_rag"),
                "dataset_name": run.get("dataset_name"),
                "model": run.get("model"),
                "workflow_preset": run.get("workflow_preset"),
                "split": run.get("split"),
                "fold": run.get("fold"),
                "experiment_run_id": run.get("run_id"),
                "split_manifest": run.get("split_manifest"),
            }
        )
    return entries


def _slug_path_label(value: str) -> str:
    label = Path(str(value)).name or str(value)
    return "".join(ch if ch.isalnum() or ch in {"-", "_"} else "_" for ch in label)


def _row_from_summary(summary: dict[str, Any], entry: dict[str, Any]) -> dict[str, Any]:
    accuracy = summary.get("accuracy", {}) or {}
    billed = summary.get("billed_accuracy", {}) or {}
    sdk = summary.get("sdk_node_counts", {}) or {}
    skills = summary.get("operator_skill_counts", {}) or {}
    error_rules = summary.get("error_rule_counts", {}) or {}
    official = summary.get("official_score_counts", {}) or {}
    artifact_diff = summary.get("artifact_diff_coverage", {}) or {}
    validators = summary.get("validator_check_coverage", {}) or {}
    workflow_features = summary.get("workflow_feature_coverage", {}) or {}
    reproducibility = summary.get("reproducibility_coverage", {}) or {}
    repair_governance = summary.get("repair_governance", {}) or {}
    trusted_audit = summary.get("trusted_run_audit", {}) or {}
    return {
        "outcomes_dir": str(summary.get("outcomes_dir") or entry.get("outcomes_dir")),
        "dataset_name": entry.get("dataset_name") or summary.get("dataset_name"),
        "model": entry.get("model") or _first_model(summary),
        "workflow_preset": entry.get("workflow_preset") or _first_item(summary.get("workflow_presets", [])),
        "split": entry.get("split"),
        "fold": entry.get("fold"),
        "experiment_run_id": entry.get("experiment_run_id") or summary.get("experiment_run_id"),
        "task_count": summary.get("task_count", 0),
        "raw_correct_count": accuracy.get("raw_correct_count", 0),
        "raw_accuracy": accuracy.get("raw_accuracy", 0.0),
        "trusted_correct_count": accuracy.get("trusted_correct_count", 0),
        "trusted_accuracy": accuracy.get("trusted_accuracy", 0.0),
        "agent_only_correct_count": accuracy.get("agent_only_correct_count", 0),
        "agent_only_accuracy": accuracy.get("agent_only_accuracy", 0.0),
        "avg_score": accuracy.get("avg_score", 0.0),
        "avg_execution_time_sec": accuracy.get("avg_execution_time_sec", 0.0),
        "avg_sdk_cost_usd": accuracy.get("avg_sdk_cost_usd", 0.0),
        "billed_sample_count": billed.get("billed_sample_count", 0),
        "billed_raw_accuracy": billed.get("billed_raw_accuracy", 0.0),
        "artifact_diff_present_count": artifact_diff.get("present_count", 0),
        "full_reproducibility_count": reproducibility.get("full_reproducibility_count", 0),
        "full_reproducibility_rate": reproducibility.get("full_reproducibility_rate", 0.0),
        "reproducibility_field_counts": reproducibility.get("field_counts", {}),
        "experiment_plan_hash_present_count": reproducibility.get("experiment_plan_hash_present_count", 0),
        "split_manifest_hash_present_count": reproducibility.get("split_manifest_hash_present_count", 0),
        "trajectory_hash_present_count": (reproducibility.get("field_counts", {}) or {}).get(
            "trajectory_hash_present",
            0,
        ),
        "sdk_node_count": sdk.get("total", 0),
        "strict_sdk_node_failure_count": sdk.get("strict_failure_total", 0),
        "sdk_recovered_after_error_count": sdk.get("recovered_after_error_total", 0),
        "sdk_node_distribution": sdk.get("by_node", {}),
        "sdk_backend_distribution": sdk.get("by_backend", {}),
        "sdk_runtime_stage_distribution": sdk.get("by_runtime_stage", {}),
        "sdk_tasks_with_strict_failures": sdk.get("tasks_with_strict_sdk_failures", 0),
        "sdk_tasks_with_recovered_after_error": sdk.get("tasks_with_recovered_after_error", 0),
        "workflow_feature_enabled_distribution": workflow_features.get("enabled_counts", {}),
        "workflow_feature_stage_distribution": workflow_features.get("stage_counts", {}),
        "workflow_feature_source_distribution": workflow_features.get("source_counts", {}),
        "grounding_contract_present_count": workflow_features.get("grounding_contract_present_count", 0),
        "plan_ir_present_count": workflow_features.get("plan_ir_present_count", 0),
        "agent_runtime_contract_present_count": workflow_features.get(
            "agent_runtime_contract_present_count",
            0,
        ),
        "operator_skill_count": skills.get("total", 0),
        "operator_skill_source_distribution": skills.get("by_source", {}),
        "operator_skill_capability_distribution": skills.get("by_capability", {}),
        "operator_skill_matched_failure_distribution": skills.get("by_matched_failure_code", {}),
        "error_rule_count": error_rules.get("total", 0),
        "error_rule_source_distribution": error_rules.get("by_source", {}),
        "error_rule_capability_distribution": error_rules.get("by_capability", {}),
        "error_rule_matched_failure_distribution": error_rules.get("by_matched_failure_code", {}),
        "public_validator_ran_count": validators.get("public_validator_ran_count", 0),
        "public_validator_contract_check_count": validators.get("contract_check_count", 0),
        "validator_check_name_distribution": validators.get("check_name_counts", {}),
        "official_score_visible_to_agent_count": official.get("visible_to_agent_state_count", 0),
        "official_score_driven_repair_count": official.get("driven_repair_count", 0),
        "repair_attempt_total": repair_governance.get("repair_attempt_total", 0),
        "avg_repair_attempts_per_task": repair_governance.get("avg_repair_attempts_per_task", 0.0),
        "max_repair_attempts_observed": repair_governance.get("max_repair_attempts_observed", 0),
        "public_repair_signal_count": repair_governance.get("public_repair_signal_count", 0),
        "runtime_error_repair_signal_count": repair_governance.get("runtime_error_repair_signal_count", 0),
        "bounded_repair_policy_satisfied_count": repair_governance.get(
            "bounded_repair_policy_satisfied_count",
            0,
        ),
        "bounded_repair_policy_violation_count": repair_governance.get(
            "bounded_repair_policy_violation_count",
            0,
        ),
        "trusted_audit_pass_count": trusted_audit.get("pass_count", 0),
        "trusted_audit_warn_count": trusted_audit.get("warn_count", 0),
        "trusted_audit_fail_count": trusted_audit.get("fail_count", 0),
        "trusted_audit_issue_fail_count": trusted_audit.get("issue_fail_count", 0),
        "trusted_audit_issue_warn_count": trusted_audit.get("issue_warn_count", 0),
        "trusted_audit_issue_distribution": trusted_audit.get("issue_code_counts", {}),
        "public_failure_code_distribution": summary.get("public_failure_code_distribution", {}),
        "public_failure_category_distribution": summary.get("public_failure_category_distribution", {}),
    }


def _first_model(summary: dict[str, Any]) -> str | None:
    records = summary.get("records", []) or []
    for record in records:
        if isinstance(record, dict) and record.get("model"):
            return str(record["model"])
    return None


def _first_item(value: Any) -> Any:
    if isinstance(value, list) and value:
        return value[0]
    return None


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build an offline ablation report from processing run summaries.")
    parser.add_argument("outcomes_dirs", nargs="*", help="Outcome directories to summarize.")
    parser.add_argument("--plan", help="Experiment plan JSON. Used to infer outcomes dirs when no dirs are passed.")
    parser.add_argument("--outcomes-root", default="outcomes")
    parser.add_argument("--split-manifest", help="Optional split manifest override.")
    parser.add_argument("--format", choices=["json", "markdown", "csv"], default="json")
    parser.add_argument("--output", help="Optional output path.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    report = build_ablation_report(
        outcomes_dirs=args.outcomes_dirs,
        plan_path=args.plan,
        outcomes_root=args.outcomes_root,
        split_manifest_path=args.split_manifest,
    )
    if args.output:
        path = Path(args.output)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8", newline="") as handle:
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
        _write_csv(report, handle)
    else:
        raise ValueError(f"unsupported output format: {output_format}")


def _format_markdown(report: dict[str, Any]) -> str:
    lines = [
        "| Dataset | Model | Preset | Split | Fold | Tasks | Raw Acc | Trusted Acc | Agent-only Acc | Avg Cost | Avg Time |",
        "| --- | --- | --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in report.get("rows", []) or []:
        tasks = int(row.get("task_count") or 0)
        lines.append(
            "| {dataset} | {model} | {preset} | {split} | {fold} | {tasks} | {raw} | {trusted} | {agent} | ${cost:.4f} | {time:.2f}s |".format(
                dataset=row.get("dataset_name") or "",
                model=row.get("model") or "",
                preset=row.get("workflow_preset") or "",
                split=row.get("split") or "",
                fold="" if row.get("fold") is None else row.get("fold"),
                tasks=tasks,
                raw=_format_ratio(row.get("raw_correct_count"), tasks, row.get("raw_accuracy")),
                trusted=_format_ratio(row.get("trusted_correct_count"), tasks, row.get("trusted_accuracy")),
                agent=_format_ratio(row.get("agent_only_correct_count"), tasks, row.get("agent_only_accuracy")),
                cost=float(row.get("avg_sdk_cost_usd") or 0.0),
                time=float(row.get("avg_execution_time_sec") or 0.0),
            )
        )
    if report.get("load_errors"):
        lines.extend(["", "| Load Error | Detail |", "| --- | --- |"])
        for item in report["load_errors"]:
            lines.append(f"| {item.get('outcomes_dir')} | {item.get('error')} |")
    return "\n".join(lines) + "\n"


def _write_csv(report: dict[str, Any], handle: TextIO) -> None:
    fieldnames = [
        "dataset_name",
        "model",
        "workflow_preset",
        "split",
        "fold",
        "experiment_run_id",
        "task_count",
        "raw_correct_count",
        "raw_accuracy",
        "trusted_correct_count",
        "trusted_accuracy",
        "agent_only_correct_count",
        "agent_only_accuracy",
        "avg_sdk_cost_usd",
        "avg_execution_time_sec",
        "billed_sample_count",
        "billed_raw_accuracy",
        "artifact_diff_present_count",
        "full_reproducibility_count",
        "full_reproducibility_rate",
        "reproducibility_field_counts",
        "experiment_plan_hash_present_count",
        "split_manifest_hash_present_count",
        "trajectory_hash_present_count",
        "sdk_node_count",
        "strict_sdk_node_failure_count",
        "sdk_recovered_after_error_count",
        "sdk_node_distribution",
        "sdk_backend_distribution",
        "sdk_runtime_stage_distribution",
        "sdk_tasks_with_strict_failures",
        "sdk_tasks_with_recovered_after_error",
        "workflow_feature_enabled_distribution",
        "workflow_feature_stage_distribution",
        "workflow_feature_source_distribution",
        "grounding_contract_present_count",
        "plan_ir_present_count",
        "agent_runtime_contract_present_count",
        "operator_skill_count",
        "operator_skill_source_distribution",
        "operator_skill_capability_distribution",
        "operator_skill_matched_failure_distribution",
        "error_rule_count",
        "error_rule_source_distribution",
        "error_rule_capability_distribution",
        "error_rule_matched_failure_distribution",
        "public_validator_ran_count",
        "public_validator_contract_check_count",
        "validator_check_name_distribution",
        "official_score_visible_to_agent_count",
        "official_score_driven_repair_count",
        "repair_attempt_total",
        "avg_repair_attempts_per_task",
        "max_repair_attempts_observed",
        "public_repair_signal_count",
        "runtime_error_repair_signal_count",
        "bounded_repair_policy_satisfied_count",
        "bounded_repair_policy_violation_count",
        "trusted_audit_pass_count",
        "trusted_audit_warn_count",
        "trusted_audit_fail_count",
        "trusted_audit_issue_fail_count",
        "trusted_audit_issue_warn_count",
        "trusted_audit_issue_distribution",
        "outcomes_dir",
    ]
    writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="ignore")
    writer.writeheader()
    for row in report.get("rows", []) or []:
        writable = dict(row)
        for key in (
            "sdk_node_distribution",
            "sdk_backend_distribution",
            "sdk_runtime_stage_distribution",
            "operator_skill_source_distribution",
            "operator_skill_capability_distribution",
            "operator_skill_matched_failure_distribution",
            "error_rule_source_distribution",
            "error_rule_capability_distribution",
            "error_rule_matched_failure_distribution",
            "validator_check_name_distribution",
            "workflow_feature_enabled_distribution",
            "workflow_feature_stage_distribution",
            "workflow_feature_source_distribution",
            "reproducibility_field_counts",
            "trusted_audit_issue_distribution",
        ):
            writable[key] = json.dumps(writable.get(key, {}), ensure_ascii=False, sort_keys=True)
        writer.writerow(writable)


def _format_ratio(count: Any, total: int, ratio: Any) -> str:
    return f"{int(count or 0)}/{total} = {float(ratio or 0.0) * 100:.2f}%"


if __name__ == "__main__":
    raise SystemExit(main())
