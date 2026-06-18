from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path
from typing import Any


RUN_SUMMARY_NAME = "run_summary.json"
MAX_STATIC_SCAN_BYTES = 2_000_000
FORBIDDEN_ACCESS_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "FORBIDDEN_ANSWER_ARTIFACT_ACCESS",
        re.compile(
            r"\b(?:open|read_excel|read_csv|load_workbook|glob|Path|exists|copy|shutil\.\w+)\s*\([^)]*"
            r"(?:answer|ground_truth|gold|hidden)[^)]*\)",
            re.IGNORECASE | re.DOTALL,
        ),
    ),
    (
        "FORBIDDEN_EVALUATOR_ARTIFACT_ACCESS",
        re.compile(
            r"\b(?:open|read_text|read_bytes|Path|glob|exists|importlib|runpy)\s*\([^)]*"
            r"(?:eval_script|score_func|official_benchmark|evaluator)[^)]*\)",
            re.IGNORECASE | re.DOTALL,
        ),
    ),
)
TASK_SPECIFIC_PATCH_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "TASK_ID_BRANCH",
        re.compile(
            r"\b(?:if|elif|case)\b[^\n]{0,160}\b(?:task_id|task_name|task)\b[^\n]{0,80}"
            r"(?:==|!=| in | not in )[^\n]{0,80}\bT\d{2,}\b",
            re.IGNORECASE,
        ),
    ),
    (
        "TASK_ID_LITERAL_BRANCH",
        re.compile(
            r"\b(?:if|elif|case)\b[^\n]{0,160}\bT\d{2,}\b[^\n]{0,80}"
            r"(?:==|!=| in | not in )",
            re.IGNORECASE,
        ),
    ),
)


def audit_run_summary(path: str | Path) -> dict[str, Any]:
    summary_path = Path(path)
    data = json.loads(summary_path.read_text(encoding="utf-8"))
    if _is_aggregate_summary(data):
        return {
            "schema_version": "p6.trusted_run_audit.v1",
            "run_summary_path": str(summary_path),
            "summary_schema_version": data.get("schema_version"),
            "status": "skip",
            "skip_reason": "aggregate_summary_not_per_task_attribution",
            "issue_counts": {"fail": 0, "warn": 0},
            "issues": [],
        }
    issues: list[dict[str, Any]] = []

    _require(data, "schema_version", issues)
    _require(data, "git.commit", issues)
    _require_git_status(data, issues)
    _require(data, "git.status_porcelain_sha256", issues)
    _require(data, "workflow_config", issues)
    _require(data, "workflow_config.workflow_preset", issues)
    _require(data, "workflow_config.config_sha256", issues)
    _require(data, "workflow_config.workflow_variants_sha256", issues)
    _require_experiment_binding(data, issues)
    _require(data, "artifact_hashes", issues)
    _require(data, "trajectory_path", issues)
    _require(data, "trajectory_sha256", issues)
    _require(data, "attribution", issues)
    _require(data, "agent_runtime_contract", issues)

    attribution = data.get("attribution", {}) if isinstance(data.get("attribution"), dict) else {}
    if not attribution.get("agent_runtime_contract_present"):
        _issue(
            issues,
            "fail",
            "AGENT_RUNTIME_CONTRACT_MISSING",
            "agent runtime contract was not present in attribution",
        )
    if attribution.get("hidden_fallback_used"):
        _issue(issues, "fail", "HIDDEN_FALLBACK_USED", "hidden fallback was used")
    if attribution.get("task_specific_patch_used"):
        _issue(issues, "fail", "TASK_SPECIFIC_PATCH_USED", "task-specific patch was used")
    if attribution.get("forbidden_artifact_used"):
        _issue(issues, "fail", "FORBIDDEN_ARTIFACT_USED", "forbidden artifact was used")
    if attribution.get("official_score_driven_repair"):
        _issue(issues, "fail", "OFFICIAL_SCORE_DRIVEN_REPAIR", "official evaluator score drove repair")
    if attribution.get("official_score_visible_to_agent_state"):
        _issue(issues, "fail", "OFFICIAL_SCORE_VISIBLE", "official score was visible to agent state")
    if (
        "bounded_repair_policy_satisfied" in attribution
        and not attribution.get("bounded_repair_policy_satisfied")
    ):
        _issue(
            issues,
            "fail",
            "BOUNDED_REPAIR_POLICY_VIOLATION",
            "repair attempts or repair inputs violated the public bounded repair policy",
        )
    if int(attribution.get("sdk_node_count", 0) or 0) == 0:
        _issue(issues, "warn", "NO_SDK_NODE", "sdk_node_count is zero; this run is not Agent-only eligible")
    if int(attribution.get("strict_sdk_node_failure_count", 0) or 0) > 0:
        _issue(
            issues,
            "warn",
            "STRICT_SDK_NODE_FAILED",
            "a selected strict Claude SDK node failed and legacy fallback was blocked",
        )
    recovered_nodes = [
        node
        for node in attribution.get("sdk_nodes", []) or []
        if isinstance(node, dict) and bool(node.get("recovered_after_error", False))
    ]
    if recovered_nodes:
        _issue(
            issues,
            "warn",
            "SDK_RECOVERED_AFTER_ERROR",
            "Claude SDK node output was recovered from workspace after an error; exclude from clean Agent-only claims",
        )

    benchmark_reports = data.get("benchmark_reports", []) or []
    for index, report in enumerate(benchmark_reports):
        if not isinstance(report, dict):
            continue
        if report.get("visible_to_agent"):
            _issue(issues, "fail", "BENCHMARK_VISIBLE_TO_AGENT", f"benchmark report {index} is visible")
        if report.get("used_for_repair"):
            _issue(issues, "fail", "BENCHMARK_USED_FOR_REPAIR", f"benchmark report {index} used for repair")

    output_files = data.get("output_files", []) or []
    artifact_hashes = data.get("artifact_hashes", {}) or {}
    if output_files and not artifact_hashes:
        _issue(issues, "fail", "MISSING_ARTIFACT_HASHES", "output files exist but artifact_hashes is empty")
    missing_hashes = [path for path in output_files if str(path) not in artifact_hashes]
    if missing_hashes:
        _issue(issues, "fail", "OUTPUT_WITHOUT_HASH", f"outputs missing hashes: {missing_hashes}")
    for output_path in output_files:
        output_key = str(output_path)
        expected_hash = artifact_hashes.get(output_key)
        if not expected_hash:
            continue
        resolved_output = _resolve_artifact_path(output_key, summary_path.parent)
        if not resolved_output.is_file():
            _issue(issues, "fail", "OUTPUT_ARTIFACT_MISSING", f"output artifact not found: {output_key}")
            continue
        actual_hash = _file_sha256(resolved_output)
        if actual_hash != expected_hash:
            _issue(
                issues,
                "fail",
                "OUTPUT_ARTIFACT_HASH_MISMATCH",
                f"output artifact hash mismatch: {output_key}",
            )

    trajectory_path = data.get("trajectory_path")
    if trajectory_path and not Path(trajectory_path).exists():
        _issue(issues, "warn", "TRAJECTORY_PATH_MISSING_ON_DISK", f"trajectory path not found: {trajectory_path}")
    elif trajectory_path:
        trajectory_file = Path(trajectory_path)
        actual_trajectory_hash = _file_sha256(trajectory_file)
        expected_trajectory_hash = data.get("trajectory_sha256")
        if expected_trajectory_hash and actual_trajectory_hash != expected_trajectory_hash:
            _issue(
                issues,
                "fail",
                "TRAJECTORY_HASH_MISMATCH",
                f"trajectory hash mismatch: {trajectory_path}",
            )
        _scan_text_artifact(path=trajectory_file, artifact_role="trajectory", issues=issues)

    for output_path in output_files:
        resolved_output = _resolve_artifact_path(str(output_path), summary_path.parent)
        if _is_text_like(resolved_output):
            _scan_text_artifact(path=resolved_output, artifact_role="output_artifact", issues=issues)

    status = _status_from_issues(issues)
    return {
        "schema_version": "p6.trusted_run_audit.v1",
        "run_summary_path": str(summary_path),
        "task_name": data.get("task_name"),
        "score": data.get("score"),
        "trusted_eligible": bool(attribution.get("trusted_eligible", False)),
        "agent_only_eligible": bool(attribution.get("agent_only_eligible", False)),
        "agent_runtime_contract_present": bool(attribution.get("agent_runtime_contract_present", False)),
        "status": status,
        "issue_counts": _issue_counts(issues),
        "issues": issues,
    }


def audit_outcomes_dir(path: str | Path) -> dict[str, Any]:
    root = Path(path)
    reports = []
    skipped = []
    for summary_path in sorted(root.rglob(RUN_SUMMARY_NAME)):
        try:
            report = audit_run_summary(summary_path)
            if report.get("status") == "skip":
                skipped.append(report)
            else:
                reports.append(report)
        except Exception as exc:
            reports.append(
                {
                    "schema_version": "p6.trusted_run_audit.v1",
                    "run_summary_path": str(summary_path),
                    "status": "fail",
                    "issue_counts": {"fail": 1, "warn": 0},
                    "issues": [
                        {
                            "severity": "fail",
                            "code": "AUDIT_LOAD_ERROR",
                            "message": repr(exc),
                        }
                    ],
                }
            )
    fail_count = sum(1 for report in reports if report.get("status") == "fail")
    warn_count = sum(1 for report in reports if report.get("status") == "warn")
    top_level_issues: list[dict[str, Any]] = []
    if not reports:
        _issue(
            top_level_issues,
            "warn",
            "NO_PER_TASK_RUN_SUMMARIES",
            "no per-task attribution run_summary.json files were found",
        )
        warn_count += 1
    return {
        "schema_version": "p6.trusted_outcomes_audit.v1",
        "outcomes_dir": str(root),
        "run_summary_count": len(reports),
        "skipped_summary_count": len(skipped),
        "status": "fail" if fail_count else "warn" if warn_count else "pass",
        "fail_count": fail_count,
        "warn_count": warn_count,
        "top_level_issues": top_level_issues,
        "reports": reports,
        "skipped_reports": skipped,
    }


def _is_aggregate_summary(data: dict[str, Any]) -> bool:
    schema_version = str(data.get("schema_version", ""))
    if schema_version.startswith("p0.aggregate"):
        return True
    return isinstance(data.get("records"), list) and not isinstance(data.get("attribution"), dict)


def _require(data: dict[str, Any], dotted_key: str, issues: list[dict[str, Any]]) -> None:
    current: Any = data
    for part in dotted_key.split("."):
        if not isinstance(current, dict) or part not in current or current.get(part) in (None, "", {}):
            _issue(issues, "fail", "MISSING_REQUIRED_FIELD", f"missing required field: {dotted_key}")
            return
        current = current[part]


def _require_git_status(data: dict[str, Any], issues: list[dict[str, Any]]) -> None:
    git = data.get("git", {}) if isinstance(data.get("git"), dict) else {}
    if any(key in git for key in ("status_porcelain", "status_short")):
        return
    _issue(
        issues,
        "fail",
        "MISSING_REQUIRED_FIELD",
        "missing required field: git.status_porcelain or git.status_short",
    )


def _require_experiment_binding(data: dict[str, Any], issues: list[dict[str, Any]]) -> None:
    workflow_config = data.get("workflow_config", {}) if isinstance(data.get("workflow_config"), dict) else {}
    experiment_run_id = workflow_config.get("experiment_run_id")
    experiment_plan = workflow_config.get("experiment_plan")
    experiment_plan_sha = workflow_config.get("experiment_plan_sha256")
    split_manifest = workflow_config.get("split_manifest")
    split_manifest_sha = workflow_config.get("split_manifest_sha256")
    if experiment_run_id and (not experiment_plan or not experiment_plan_sha):
        _issue(
            issues,
            "fail",
            "EXPERIMENT_RUN_WITHOUT_PLAN_BINDING",
            "experiment_run_id is present but experiment_plan or experiment_plan_sha256 is missing",
        )
    if split_manifest and not split_manifest_sha:
        _issue(
            issues,
            "fail",
            "SPLIT_MANIFEST_WITHOUT_HASH",
            "split_manifest is present but split_manifest_sha256 is missing",
        )


def _file_sha256(path: Path) -> str | None:
    if not path.is_file():
        return None
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _scan_text_artifact(*, path: Path, artifact_role: str, issues: list[dict[str, Any]]) -> None:
    if not path.is_file():
        return
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")[:MAX_STATIC_SCAN_BYTES]
    except Exception as exc:
        _issue(
            issues,
            "warn",
            "STATIC_SCAN_READ_ERROR",
            f"could not static-scan {artifact_role}: {path}: {exc!r}",
        )
        return
    for code, pattern in FORBIDDEN_ACCESS_PATTERNS:
        match = pattern.search(text)
        if match:
            _issue(
                issues,
                "fail",
                code,
                f"{artifact_role} appears to access forbidden benchmark artifacts: {path}",
                evidence={"path": str(path), "match_preview": _preview_match(match.group(0))},
            )
    for code, pattern in TASK_SPECIFIC_PATCH_PATTERNS:
        match = pattern.search(text)
        if match:
            _issue(
                issues,
                "fail",
                code,
                f"{artifact_role} appears to branch on benchmark task id: {path}",
                evidence={"path": str(path), "match_preview": _preview_match(match.group(0))},
            )


def _is_text_like(path: Path) -> bool:
    return path.suffix.lower() in {
        ".csv",
        ".json",
        ".jsonl",
        ".log",
        ".md",
        ".py",
        ".txt",
        ".yaml",
        ".yml",
    }


def _preview_match(value: str) -> str:
    return " ".join(value.split())[:240]


def _resolve_artifact_path(path: str, summary_dir: Path) -> Path:
    item = Path(path)
    if item.is_absolute() or item.is_file():
        return item
    return summary_dir / item


def _issue(
    issues: list[dict[str, Any]],
    severity: str,
    code: str,
    message: str,
    evidence: dict[str, Any] | None = None,
) -> None:
    item = {"severity": severity, "code": code, "message": message}
    if evidence:
        item["evidence"] = evidence
    issues.append(item)


def _status_from_issues(issues: list[dict[str, Any]]) -> str:
    if any(issue["severity"] == "fail" for issue in issues):
        return "fail"
    if any(issue["severity"] == "warn" for issue in issues):
        return "warn"
    return "pass"


def _issue_counts(issues: list[dict[str, Any]]) -> dict[str, int]:
    return {
        "fail": sum(1 for issue in issues if issue["severity"] == "fail"),
        "warn": sum(1 for issue in issues if issue["severity"] == "warn"),
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Audit processing run summaries for trusted-result requirements.")
    parser.add_argument("path", help="run_summary.json or outcomes directory.")
    parser.add_argument("--output", help="Optional output JSON path.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    path = Path(args.path)
    report = audit_run_summary(path) if path.is_file() else audit_outcomes_dir(path)
    text = json.dumps(report, indent=2, ensure_ascii=False, default=str)
    if args.output:
        output = Path(args.output)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(text + "\n", encoding="utf-8")
    else:
        print(text)
    return 0 if report.get("status") in {"pass", "warn"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
