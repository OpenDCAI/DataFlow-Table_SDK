from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, TextIO

from tableflows.processing.experiment_summary import build_experiment_summary
from tableflows.processing.failure_taxonomy import explain_failure_distribution
from tableflows.processing.trusted_run_audit import audit_outcomes_dir


def build_production_review(
    *,
    outcomes_dir: str | Path,
    split_manifest_path: str | Path | None = None,
) -> dict[str, Any]:
    summary = build_experiment_summary(outcomes_dir, split_manifest_path=split_manifest_path)
    audit = audit_outcomes_dir(outcomes_dir)
    checklist = _build_checklist(summary, audit)
    risks = _risk_summary(summary, audit)
    human_checklist = _human_review_checklist(summary, audit, risks)
    return {
        "schema_version": "p6.production_review.v1",
        "outcomes_dir": str(Path(outcomes_dir)),
        "status": _review_status(checklist),
        "summary": {
            "task_count": summary.get("task_count", 0),
            "raw_accuracy": (summary.get("accuracy", {}) or {}).get("raw_accuracy", 0.0),
            "trusted_accuracy": (summary.get("accuracy", {}) or {}).get("trusted_accuracy", 0.0),
            "agent_only_accuracy": (summary.get("accuracy", {}) or {}).get("agent_only_accuracy", 0.0),
            "avg_sdk_cost_usd": (summary.get("accuracy", {}) or {}).get("avg_sdk_cost_usd", 0.0),
            "avg_execution_time_sec": (summary.get("accuracy", {}) or {}).get("avg_execution_time_sec", 0.0),
            "artifact_diff_present_count": (summary.get("artifact_diff_coverage", {}) or {}).get(
                "present_count",
                0,
            ),
            "strict_sdk_node_failure_count": (summary.get("sdk_node_counts", {}) or {}).get(
                "strict_failure_total",
                0,
            ),
            "sdk_recovered_after_error_count": (summary.get("sdk_node_counts", {}) or {}).get(
                "recovered_after_error_total",
                0,
            ),
            "full_reproducibility_count": (summary.get("reproducibility_coverage", {}) or {}).get(
                "full_reproducibility_count",
                0,
            ),
            "full_reproducibility_rate": (summary.get("reproducibility_coverage", {}) or {}).get(
                "full_reproducibility_rate",
                0.0,
            ),
            "experiment_run_id_present_count": (summary.get("reproducibility_coverage", {}) or {}).get(
                "experiment_run_id_present_count",
                0,
            ),
            "experiment_plan_hash_present_count": (summary.get("reproducibility_coverage", {}) or {}).get(
                "experiment_plan_hash_present_count",
                0,
            ),
            "split_manifest_hash_present_count": (summary.get("reproducibility_coverage", {}) or {}).get(
                "split_manifest_hash_present_count",
                0,
            ),
            "public_failure_code_distribution": summary.get("public_failure_code_distribution", {}),
            "public_failure_category_distribution": summary.get("public_failure_category_distribution", {}),
            "agent_runtime_contract_present_count": (summary.get("workflow_feature_coverage", {}) or {}).get(
                "agent_runtime_contract_present_count",
                0,
            ),
            "audited_run_summary_count": audit.get("run_summary_count", 0),
            "skipped_aggregate_summary_count": audit.get("skipped_summary_count", 0),
        },
        "failure_taxonomy": summary.get("public_failure_taxonomy", []),
        "audit_status": audit.get("status"),
        "checklist": checklist,
        "human_review_checklist": human_checklist,
        "risk_summary": risks,
    }


def _build_checklist(summary: dict[str, Any], audit: dict[str, Any]) -> list[dict[str, Any]]:
    accuracy = summary.get("accuracy", {}) or {}
    official = summary.get("official_score_counts", {}) or {}
    sdk = summary.get("sdk_node_counts", {}) or {}
    artifact_diff = summary.get("artifact_diff_coverage", {}) or {}
    reproducibility = summary.get("reproducibility_coverage", {}) or {}
    workflow_features = summary.get("workflow_feature_coverage", {}) or {}
    task_count = int(summary.get("task_count", 0) or 0)
    return [
        _check(
            "run_summaries_audited",
            audit.get("run_summary_count", 0) > 0 and audit.get("status") != "fail",
            "{audited} per-task run_summary files audited; {skipped} aggregate summaries skipped; status={status}".format(
                audited=audit.get("run_summary_count", 0),
                skipped=audit.get("skipped_summary_count", 0),
                status=audit.get("status"),
            ),
        ),
        _check(
            "no_official_score_repair",
            int(official.get("driven_repair_count", 0) or 0) == 0,
            f"official-score-driven repair count={official.get('driven_repair_count', 0)}",
        ),
        _check(
            "official_score_not_visible",
            int(official.get("visible_to_agent_state_count", 0) or 0) == 0,
            f"official score visible count={official.get('visible_to_agent_state_count', 0)}",
        ),
        _check(
            "agent_only_denominator_present",
            int(accuracy.get("agent_only_eligible_count", 0) or 0) > 0,
            f"agent-only eligible count={accuracy.get('agent_only_eligible_count', 0)}",
            severity_if_fail="warn",
        ),
        _check(
            "sdk_nodes_present",
            int(sdk.get("total", 0) or 0) > 0,
            f"sdk node count={sdk.get('total', 0)}",
            severity_if_fail="warn",
        ),
        _check(
            "strict_sdk_nodes_no_failures",
            int(sdk.get("strict_failure_total", 0) or 0) == 0,
            f"strict SDK node failure count={sdk.get('strict_failure_total', 0)}",
            severity_if_fail="warn",
        ),
        _check(
            "sdk_nodes_no_recovered_after_error",
            int(sdk.get("recovered_after_error_total", 0) or 0) == 0,
            f"SDK recovered-after-error count={sdk.get('recovered_after_error_total', 0)}",
            severity_if_fail="warn",
        ),
        _check(
            "agent_runtime_contract_present",
            task_count > 0
            and int(workflow_features.get("agent_runtime_contract_present_count", 0) or 0) == task_count,
            "agent runtime contract present count={runtime}/{total}".format(
                runtime=workflow_features.get("agent_runtime_contract_present_count", 0),
                total=task_count,
            ),
        ),
        _check(
            "trusted_accuracy_reportable",
            int(accuracy.get("trusted_eligible_count", 0) or 0) > 0,
            f"trusted eligible count={accuracy.get('trusted_eligible_count', 0)}",
        ),
        _check(
            "artifact_diff_present",
            int(artifact_diff.get("present_count", 0) or 0) > 0,
            f"artifact diff present count={artifact_diff.get('present_count', 0)}",
            severity_if_fail="warn",
        ),
        _check(
            "full_reproducibility_complete",
            task_count > 0 and int(reproducibility.get("full_reproducibility_count", 0) or 0) == task_count,
            "full reproducibility count={full}/{total}; experiment_run_id={run_id}; plan_hash={plan}; split_hash={split}".format(
                full=reproducibility.get("full_reproducibility_count", 0),
                total=task_count,
                run_id=reproducibility.get("experiment_run_id_present_count", 0),
                plan=reproducibility.get("experiment_plan_hash_present_count", 0),
                split=reproducibility.get("split_manifest_hash_present_count", 0),
            ),
        ),
    ]


def _check(
    name: str,
    passed: bool,
    detail: str,
    *,
    severity_if_fail: str = "fail",
) -> dict[str, Any]:
    return {
        "name": name,
        "status": "pass" if passed else severity_if_fail,
        "detail": detail,
    }


def _risk_summary(summary: dict[str, Any], audit: dict[str, Any]) -> list[dict[str, Any]]:
    risks = []
    if audit.get("status") == "fail":
        risks.append(
            {
                "level": "high",
                "area": "trust",
                "message": "At least one run summary failed trusted-result audit.",
            }
        )
    failures = summary.get("public_failure_code_distribution", {}) or {}
    taxonomy = explain_failure_distribution(failures)
    for item in sorted(taxonomy, key=lambda row: (-int(row.get("count", 0)), str(row.get("code"))))[:5]:
        risks.append(
            {
                "level": "medium",
                "area": item.get("category", "public_validator"),
                "message": "{code}: {count} occurrences; capability={capability}; remediation={remediation}".format(
                    code=item.get("code"),
                    count=item.get("count"),
                    capability=item.get("capability"),
                    remediation=item.get("remediation"),
                ),
            }
        )
    if not risks:
        risks.append({"level": "low", "area": "review", "message": "No high-level review risks detected."})
    return risks


def _human_review_checklist(
    summary: dict[str, Any],
    audit: dict[str, Any],
    risks: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    accuracy = summary.get("accuracy", {}) or {}
    billed = summary.get("billed_accuracy", {}) or {}
    artifact_diff = summary.get("artifact_diff_coverage", {}) or {}
    failure_categories = summary.get("public_failure_category_distribution", {}) or {}
    sdk = summary.get("sdk_node_counts", {}) or {}
    official = summary.get("official_score_counts", {}) or {}
    workflow_features = summary.get("workflow_feature_coverage", {}) or {}
    task_count = int(summary.get("task_count", 0) or 0)
    high_risk_count = sum(int(item.get("level") == "high") for item in risks)
    return [
        _human_item(
            "trust_gate",
            "Trust gate",
            "Confirm there is no hidden fallback, task-specific patch, or official-score-driven repair.",
            priority="high" if audit.get("status") == "fail" else "normal",
            evidence={
                "audit_status": audit.get("status"),
                "audit_fail_count": audit.get("fail_count", 0),
                "official_score_driven_repair_count": official.get("driven_repair_count", 0),
                "official_score_visible_count": official.get("visible_to_agent_state_count", 0),
            },
        ),
        _human_item(
            "agent_attribution",
            "Agent attribution",
            "Check Agent-only denominator, runtime contract coverage, and strict SDK node failures before interpreting model capability.",
            priority="high"
            if int(sdk.get("strict_failure_total", 0) or 0)
            or int(sdk.get("recovered_after_error_total", 0) or 0)
            or int(workflow_features.get("agent_runtime_contract_present_count", 0) or 0) < task_count
            else "normal",
            evidence={
                "sdk_node_count": sdk.get("total", 0),
                "agent_only_eligible_count": accuracy.get("agent_only_eligible_count", 0),
                "agent_runtime_contract_present_count": workflow_features.get(
                    "agent_runtime_contract_present_count",
                    0,
                ),
                "strict_sdk_node_failure_count": sdk.get("strict_failure_total", 0),
                "sdk_recovered_after_error_count": sdk.get("recovered_after_error_total", 0),
            },
        ),
        _human_item(
            "accuracy_cost_time",
            "Accuracy, cost, time",
            "Review raw/trusted/Agent-only accuracy together with billed sample count, average SDK cost, and runtime.",
            priority="normal",
            evidence={
                "task_count": task_count,
                "raw_accuracy": accuracy.get("raw_accuracy", 0.0),
                "trusted_accuracy": accuracy.get("trusted_accuracy", 0.0),
                "agent_only_accuracy": accuracy.get("agent_only_accuracy", 0.0),
                "billed_sample_count": billed.get("billed_sample_count", 0),
                "avg_sdk_cost_usd": accuracy.get("avg_sdk_cost_usd", 0.0),
                "avg_execution_time_sec": accuracy.get("avg_execution_time_sec", 0.0),
            },
        ),
        _human_item(
            "artifact_diff",
            "Artifact diff",
            "Open sampled run_summary files and inspect artifact_diff for schema, row-count, sheet, and empty-output anomalies.",
            priority="high" if int(artifact_diff.get("present_count", 0) or 0) < task_count else "normal",
            evidence={
                "artifact_diff_present_count": artifact_diff.get("present_count", 0),
                "artifact_diff_present_rate": artifact_diff.get("present_rate", 0.0),
            },
        ),
        _human_item(
            "failure_taxonomy",
            "Failure taxonomy",
            "Inspect top public failure categories and decide whether they imply a general validator/operator/prompt improvement.",
            priority="high" if failure_categories else "normal",
            evidence={
                "public_failure_category_distribution": failure_categories,
            },
        ),
        _human_item(
            "trajectory_reproducibility",
            "Trajectory reproducibility",
            "Confirm trajectory, artifact, git, workflow, runtime contract, experiment plan, run-id, and split hashes exist before using results in a report.",
            priority="high" if high_risk_count else "normal",
            evidence={
                "run_summary_count": audit.get("run_summary_count", 0),
                "skipped_aggregate_summary_count": audit.get("skipped_summary_count", 0),
                "audit_warn_count": audit.get("warn_count", 0),
                "high_risk_count": high_risk_count,
                "full_reproducibility_count": (summary.get("reproducibility_coverage", {}) or {}).get(
                    "full_reproducibility_count",
                    0,
                ),
                "experiment_plan_hash_present_count": (summary.get("reproducibility_coverage", {}) or {}).get(
                    "experiment_plan_hash_present_count",
                    0,
                ),
                "split_manifest_hash_present_count": (summary.get("reproducibility_coverage", {}) or {}).get(
                    "split_manifest_hash_present_count",
                    0,
                ),
            },
        ),
    ]


def _human_item(
    item_id: str,
    title: str,
    instruction: str,
    *,
    priority: str,
    evidence: dict[str, Any],
) -> dict[str, Any]:
    return {
        "id": item_id,
        "title": title,
        "priority": priority,
        "instruction": instruction,
        "evidence": evidence,
    }


def _review_status(checklist: list[dict[str, Any]]) -> str:
    if any(item["status"] == "fail" for item in checklist):
        return "fail"
    if any(item["status"] == "warn" for item in checklist):
        return "warn"
    return "pass"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build a production-style review checklist for processing outcomes.")
    parser.add_argument("outcomes_dir")
    parser.add_argument("--split-manifest")
    parser.add_argument("--format", choices=["json", "markdown"], default="json")
    parser.add_argument("--output")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    review = build_production_review(
        outcomes_dir=args.outcomes_dir,
        split_manifest_path=args.split_manifest,
    )
    if args.output:
        path = Path(args.output)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as handle:
            _write_review(review, args.format, handle)
    else:
        _write_review(review, args.format, sys.stdout)
    return 0 if review.get("status") in {"pass", "warn"} else 1


def _write_review(review: dict[str, Any], output_format: str, handle: TextIO) -> None:
    if output_format == "json":
        handle.write(json.dumps(review, indent=2, ensure_ascii=False, default=str))
        handle.write("\n")
        return
    if output_format != "markdown":
        raise ValueError(f"unsupported format: {output_format}")
    summary = review.get("summary", {}) or {}
    handle.write(f"# Production Review\n\n")
    handle.write(f"Status: **{review.get('status')}**\n\n")
    handle.write("| Metric | Value |\n| --- | ---: |\n")
    handle.write(f"| Task count | {summary.get('task_count', 0)} |\n")
    handle.write(f"| Raw accuracy | {float(summary.get('raw_accuracy', 0.0)) * 100:.2f}% |\n")
    handle.write(f"| Trusted accuracy | {float(summary.get('trusted_accuracy', 0.0)) * 100:.2f}% |\n")
    handle.write(f"| Agent-only accuracy | {float(summary.get('agent_only_accuracy', 0.0)) * 100:.2f}% |\n\n")
    handle.write("| Checklist | Status | Detail |\n| --- | --- | --- |\n")
    for item in review.get("checklist", []) or []:
        handle.write(f"| {item.get('name')} | {item.get('status')} | {item.get('detail')} |\n")
    handle.write("\n| Risk | Area | Message |\n| --- | --- | --- |\n")
    for item in review.get("risk_summary", []) or []:
        handle.write(f"| {item.get('level')} | {item.get('area')} | {item.get('message')} |\n")
    handle.write("\n| Human Review Item | Priority | Instruction |\n| --- | --- | --- |\n")
    for item in review.get("human_review_checklist", []) or []:
        handle.write(f"| {item.get('title')} | {item.get('priority')} | {item.get('instruction')} |\n")


if __name__ == "__main__":
    raise SystemExit(main())
