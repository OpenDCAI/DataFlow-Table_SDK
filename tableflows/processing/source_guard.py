from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any, TextIO

import yaml


def build_source_guard_report(repo_root: str | Path = ".") -> dict[str, Any]:
    root = Path(repo_root)
    processing = root / "tableflows" / "processing"
    config_path = processing / "config.yaml"
    runner_path = processing / "runner.py"
    sdk_nodes_path = processing / "claude_sdk_nodes.py"
    plan_path = processing / "experiment_plan.py"
    plan_runner_path = processing / "experiment_plan_runner.py"
    variants_path = processing / "workflow_variants.yaml"
    error_rules_path = processing / "error_rules.py"
    operator_skills_path = processing / "operator_skills.py"
    validators_path = processing / "validators.py"
    validator_catalog_path = processing / "validator_catalog.py"
    runtime_contract_path = processing / "agent_runtime_contract.py"
    completion_audit_path = processing / "completion_audit.py"
    workflow_search_path = processing / "workflow_search.py"
    trusted_run_audit_path = processing / "trusted_run_audit.py"
    experiment_summary_path = processing / "experiment_summary.py"
    experiment_report_path = processing / "experiment_report.py"
    dataset_inventory_path = processing / "dataset_inventory.py"
    smoke_path = processing / "smoke_engine.py"
    workflow_path = processing / "workflow.py"

    checks = [
        _check(
            name="smoke_engine_removed",
            passed=not smoke_path.exists(),
            evidence={"path": str(smoke_path), "exists": smoke_path.exists()},
        ),
        _check(
            name="runner_blocks_smoke_strategy",
            passed=_file_contains(runner_path, "processing smoke fallback is disabled"),
            evidence={"path": str(runner_path)},
        ),
        _check(
            name="runner_does_not_import_smoke_engine",
            passed=not _file_contains(runner_path, "smoke_engine"),
            evidence={"path": str(runner_path)},
        ),
        _check(
            name="runner_excludes_recovered_sdk_from_agent_only",
            passed=all(
                _file_contains(runner_path, token)
                for token in (
                    "sdk_recovered_after_error",
                    '"agent_only_eligible": len(sdk_results) > 0 and not sdk_recovered_after_error',
                )
            ),
            evidence={"path": str(runner_path)},
        ),
        _check(
            name="runner_records_bounded_repair_policy",
            passed=_runner_records_bounded_repair_policy(runner_path),
            evidence={
                "path": str(runner_path),
                "required_tokens": [
                    "repair_policy",
                    "repair_attempt_count",
                    "max_repair_attempts",
                    "bounded_repair_policy_satisfied",
                    "official_score_driven_repair",
                ],
            },
        ),
        _check(
            name="config_has_no_plain_api_key",
            passed=_config_has_no_plain_api_key(config_path),
            evidence={"path": str(config_path)},
        ),
        _check(
            name="processing_config_has_no_empty_code_fallback",
            passed=_processing_config_has_no_empty_code_fallback(config_path),
            evidence={"path": str(config_path)},
        ),
        _check(
            name="sdk_forbidden_path_guard_present",
            passed=all(
                _file_contains(sdk_nodes_path, token)
                for token in (
                    "_is_forbidden_agent_path",
                    "ground_truth",
                    "hidden",
                    "answer.xlsx",
                    "_prepare_sdk_workspace_inputs",
                )
            ),
            evidence={"path": str(sdk_nodes_path)},
        ),
        _check(
            name="sdk_benchmark_only_fields_not_in_task_payload",
            passed=_sdk_payload_excludes_benchmark_only_fields(sdk_nodes_path),
            evidence={
                "path": str(sdk_nodes_path),
                "forbidden_fields": ["score_func_path", "eval_script", "benchmark_reports"],
            },
        ),
        _check(
            name="debugger_inputs_exclude_benchmark_only_fields",
            passed=_debugger_inputs_exclude_benchmark_only_fields(workflow_path),
            evidence={
                "path": str(workflow_path),
                "required_fields": ["public_validation_failures", "_error(state)"],
                "forbidden_fields": ["score_func_path", "eval_script", "benchmark_reports"],
            },
        ),
        _check(
            name="experiment_plan_defaults_strict_sdk",
            passed=_file_contains(plan_path, "strict_claude_sdk_nodes: bool = True"),
            evidence={"path": str(plan_path)},
        ),
        _check(
            name="experiment_plan_runner_requires_clean_command_bindings",
            passed=_experiment_plan_runner_requires_clean_command_bindings(plan_runner_path),
            evidence={
                "path": str(plan_runner_path),
                "required_tokens": [
                    "_command_binding_gate",
                    "requires_clean_command_bindings_for_execution",
                    "--strict-claude-sdk-nodes",
                ],
                "forbidden_flags": [
                    "--allow-legacy-sdk-fallback",
                    "--disable-public-validators",
                ],
            },
        ),
        _check(
            name="completion_audit_checks_bounded_repair_governance",
            passed=_completion_audit_checks_bounded_repair_governance(completion_audit_path),
            evidence={
                "path": str(completion_audit_path),
                "required_tokens": [
                    "bounded_repair_policy_violation_count",
                    "rows_with_bounded_repair_violations",
                    "_agent_row_gate",
                ],
            },
        ),
        _check(
            name="workflow_search_keeps_holdout_out_of_selection",
            passed=_workflow_search_keeps_holdout_out_of_selection(workflow_search_path),
            evidence={
                "path": str(workflow_search_path),
                "required_tokens": [
                    "holdout_used_for_selection",
                    "selection_splits",
                    "outer_holdout",
                ],
            },
        ),
        _check(
            name="workflow_variants_public_ablation_provenance",
            passed=_workflow_variants_have_public_provenance(variants_path),
            evidence={
                "path": str(variants_path),
                "required_presets": [
                    "agent_only",
                    "agent_grounding",
                    "agent_grounding_plan",
                    "agent_grounding_validators",
                    "trusted_full",
                ],
                "required_features": [
                    "grounding",
                    "plan_ir",
                    "public_validators",
                    "operator_skills",
                ],
            },
        ),
        _check(
            name="error_rules_are_public_contract_only",
            passed=_error_rules_are_public_contract_only(error_rules_path),
            evidence={
                "path": str(error_rules_path),
                "required_tokens": [
                    "BUILTIN_ERROR_RULES",
                    "public_contract_only",
                    "p4.builtin_public_error_rule",
                ],
                "forbidden_tokens": [
                    "ground_truth",
                    "answer.xlsx",
                    "official_benchmark_score",
                    "task_id",
                ],
            },
        ),
        _check(
            name="operator_skills_are_public_contract_only",
            passed=_operator_skills_are_public_contract_only(operator_skills_path),
            evidence={
                "path": str(operator_skills_path),
                "required_tokens": [
                    "BUILTIN_OPERATOR_SKILLS",
                    "p4.builtin_general_table_skill",
                    "retrieve_operator_skills",
                    "preconditions",
                    "postconditions",
                ],
                "forbidden_tokens": [
                    "ground_truth",
                    "answer.xlsx",
                    "official_benchmark_score",
                    "task_id",
                    "score_func",
                    "eval_script",
                ],
            },
        ),
        _check(
            name="validators_are_public_contract_only",
            passed=_validators_are_public_contract_only(validators_path),
            evidence={
                "path": str(validators_path),
                "required_tokens": [
                    "validate_processing_outputs",
                    "task_contract",
                    "public_validator",
                    "contract_checks",
                ],
                "forbidden_tokens": [
                    "ground_truth",
                    "answer.xlsx",
                    "official_benchmark_score",
                    "task_id",
                    "score_func",
                    "eval_script",
                ],
            },
        ),
        _check(
            name="validator_catalog_declares_public_contract_rules",
            passed=_validator_catalog_declares_public_contract_rules(validator_catalog_path),
            evidence={
                "path": str(validator_catalog_path),
                "required_tokens": [
                    "PUBLIC_VALIDATOR_CATALOG",
                    "public_contract_only",
                    "preconditions",
                    "postconditions",
                    "forbidden_when",
                    "contract_refs",
                ],
                "forbidden_tokens": [
                    "ground_truth",
                    "answer.xlsx",
                    "official_benchmark_score",
                    "task_id",
                    "score_func",
                    "eval_script",
                ],
            },
        ),
        _check(
            name="agent_runtime_contract_enforced",
            passed=_agent_runtime_contract_enforced(
                runtime_contract_path=runtime_contract_path,
                runner_path=runner_path,
                sdk_nodes_path=sdk_nodes_path,
            ),
            evidence={
                "runtime_contract_path": str(runtime_contract_path),
                "runner_path": str(runner_path),
                "sdk_nodes_path": str(sdk_nodes_path),
                "required_stages": ["planner", "executor", "verifier", "repair"],
                "required_tokens": [
                    "build_agent_runtime_contract",
                    "runtime_context_for_node",
                    "agent_runtime_contract_present",
                ],
            },
        ),
        _check(
            name="react_trace_summary_is_deterministic",
            passed=_file_contains(workflow_path, "summarize_react_trace_deterministically")
            and not _file_contains(workflow_path, "Summarize the following ReAct trace briefly."),
            evidence={
                "path": str(workflow_path),
                "required_tokens": ["summarize_react_trace_deterministically"],
                "forbidden_tokens": ["Summarize the following ReAct trace briefly."],
            },
        ),
        _check(
            name="trusted_run_audit_static_scans_trajectories",
            passed=all(
                _file_contains(trusted_run_audit_path, token)
                for token in (
                    "FORBIDDEN_ACCESS_PATTERNS",
                    "TASK_SPECIFIC_PATCH_PATTERNS",
                    "_scan_text_artifact",
                    "TASK_ID_BRANCH",
                    "FORBIDDEN_ANSWER_ARTIFACT_ACCESS",
                )
            ),
            evidence={
                "path": str(trusted_run_audit_path),
                "required_tokens": [
                    "FORBIDDEN_ACCESS_PATTERNS",
                    "TASK_SPECIFIC_PATCH_PATTERNS",
                    "_scan_text_artifact",
                    "TASK_ID_BRANCH",
                    "FORBIDDEN_ANSWER_ARTIFACT_ACCESS",
                ],
            },
        ),
        _check(
            name="trusted_run_audit_flows_into_reports",
            passed=all(
                _file_contains(experiment_summary_path, token)
                for token in (
                    "audit_run_summary",
                    "trusted_run_audit",
                    "trusted_audit_issue_codes",
                )
            )
            and all(
                _file_contains(experiment_report_path, token)
                for token in (
                    "trusted_audit_fail_count",
                    "trusted_audit_issue_distribution",
                )
            ),
            evidence={
                "experiment_summary_path": str(experiment_summary_path),
                "experiment_report_path": str(experiment_report_path),
                "required_tokens": [
                    "audit_run_summary",
                    "trusted_run_audit",
                    "trusted_audit_issue_codes",
                    "trusted_audit_fail_count",
                    "trusted_audit_issue_distribution",
                ],
            },
        ),
        _check(
            name="external_holdout_requires_public_ready_contract",
            passed=all(
                _file_contains(dataset_inventory_path, token)
                for token in (
                    "external_holdout_ready",
                    "FORBIDDEN_HOLDOUT_ARTIFACT_TOKENS",
                    "_split_preview_ready",
                    "no_forbidden_answer_or_eval_artifacts",
                )
            )
            and all(
                _file_contains(completion_audit_path, token)
                for token in (
                    "external_holdout_ready_count",
                    "external_holdout_ready",
                )
            ),
            evidence={
                "dataset_inventory_path": str(dataset_inventory_path),
                "completion_audit_path": str(completion_audit_path),
                "required_tokens": [
                    "external_holdout_ready",
                    "FORBIDDEN_HOLDOUT_ARTIFACT_TOKENS",
                    "_split_preview_ready",
                    "no_forbidden_answer_or_eval_artifacts",
                    "external_holdout_ready_count",
                ],
            },
        ),
    ]
    fail_count = sum(int(not item["passed"]) for item in checks)
    return {
        "schema_version": "p6.source_guard.v1",
        "repo_root": str(root),
        "status": "pass" if fail_count == 0 else "fail",
        "git_provenance": current_git_provenance(root),
        "summary": {
            "check_count": len(checks),
            "pass_count": len(checks) - fail_count,
            "fail_count": fail_count,
        },
        "checks": checks,
    }


def current_git_provenance(repo_root: str | Path = ".") -> dict[str, Any]:
    root = Path(repo_root)
    commit = _git_output(root, "rev-parse", "HEAD")
    status = _git_output(root, "status", "--porcelain")
    return {
        "commit": commit,
        "dirty": bool(status),
        "status_porcelain_sha256": hashlib.sha256(status.encode("utf-8")).hexdigest(),
    }


def write_source_guard_report(report: dict[str, Any], handle: TextIO) -> None:
    handle.write(json.dumps(report, indent=2, ensure_ascii=False, default=str))
    handle.write("\n")


def _check(*, name: str, passed: bool, evidence: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": name,
        "passed": bool(passed),
        "status": "pass" if passed else "fail",
        "evidence": evidence,
    }


def _file_contains(path: Path, needle: str) -> bool:
    if not path.is_file():
        return False
    return needle in path.read_text(encoding="utf-8", errors="ignore")


def _git_output(repo_root: Path, *args: str) -> str:
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=repo_root,
            check=True,
            capture_output=True,
            text=True,
        )
    except Exception:
        return ""
    return result.stdout.strip()


def _config_has_no_plain_api_key(path: Path) -> bool:
    if not path.is_file():
        return False
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    openai_config = (((data.get("api") or {}).get("openai")) or {})
    key = openai_config.get("api_key")
    return key in (None, "")


def _processing_config_has_no_empty_code_fallback(path: Path) -> bool:
    if not path.is_file():
        return False
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    react_config = data.get("react") or {}
    return "empty_code_fallback" not in react_config


def _sdk_payload_excludes_benchmark_only_fields(path: Path) -> bool:
    if not path.is_file():
        return False
    text = path.read_text(encoding="utf-8", errors="ignore")
    marker = "def _build_sdk_node_task_payload"
    if marker not in text:
        return False
    body = text.split(marker, 1)[1].split("\ndef ", 1)[0]
    forbidden = ("score_func_path", "eval_script", "benchmark_reports")
    return not any(field in body for field in forbidden)


def _debugger_inputs_exclude_benchmark_only_fields(path: Path) -> bool:
    if not path.is_file():
        return False
    text = path.read_text(encoding="utf-8", errors="ignore")
    marker = "async def debugger_node"
    if marker not in text:
        return False
    body = text.split(marker, 1)[1].split("\n        async def ", 1)[0]
    required = ("public_validation_failures", "_error(state)")
    forbidden = ("score_func_path", "eval_script", "benchmark_reports")
    return all(token in body for token in required) and not any(token in body for token in forbidden)


def _workflow_variants_have_public_provenance(path: Path) -> bool:
    if not path.is_file():
        return False
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        return False
    required_presets = [
        "agent_only",
        "agent_grounding",
        "agent_grounding_plan",
        "agent_grounding_validators",
        "trusted_full",
    ]
    if data.get("ablation_ladder") != required_presets:
        return False
    presets = data.get("workflow_presets")
    if not isinstance(presets, dict) or any(name not in presets for name in required_presets):
        return False
    for name in required_presets:
        preset = presets.get(name)
        if not isinstance(preset, dict) or not preset.get("description") or not preset.get("contribution_source"):
            return False
    provenance = data.get("feature_provenance")
    if not isinstance(provenance, dict):
        return False
    required_features = {
        "agent_runtime_contract": "P2",
        "grounding": "P1",
        "plan_ir": "P2",
        "public_validators": "P3",
        "operator_skills": "P4",
    }
    for feature, stage in required_features.items():
        item = provenance.get(feature)
        if not isinstance(item, dict):
            return False
        if item.get("stage") != stage:
            return False
        if item.get("public_contract_only") is not True:
            return False
        if not item.get("source") or not item.get("contribution"):
            return False
    return True


def _error_rules_are_public_contract_only(path: Path) -> bool:
    if not path.is_file():
        return False
    text = path.read_text(encoding="utf-8", errors="ignore")
    required = (
        "BUILTIN_ERROR_RULES",
        "public_contract_only",
        "p4.builtin_public_error_rule",
        "retrieve_error_rules",
    )
    forbidden = (
        "ground_truth",
        "answer.xlsx",
        "official_benchmark_score",
        "task_id",
    )
    return all(token in text for token in required) and not any(token in text for token in forbidden)


def _validators_are_public_contract_only(path: Path) -> bool:
    if not path.is_file():
        return False
    text = path.read_text(encoding="utf-8", errors="ignore")
    required = (
        "validate_processing_outputs",
        "task_contract",
        "public_validator",
        "contract_checks",
        "failure_codes",
    )
    forbidden = (
        "ground_truth",
        "answer.xlsx",
        "official_benchmark_score",
        "task_id",
        "score_func",
        "eval_script",
    )
    return all(token in text for token in required) and not any(token in text for token in forbidden)


def _validator_catalog_declares_public_contract_rules(path: Path) -> bool:
    if not path.is_file():
        return False
    text = path.read_text(encoding="utf-8", errors="ignore")
    required = (
        "PUBLIC_VALIDATOR_CATALOG",
        "p3.public_validator_catalog",
        "public_contract_only",
        "contract_refs",
        "failure_codes",
        "preconditions",
        "postconditions",
        "forbidden_when",
        "generalization_note",
        "public_validator_catalog_summary",
    )
    forbidden = (
        "ground_truth",
        "answer.xlsx",
        "official_benchmark_score",
        "task_id",
        "score_func",
        "eval_script",
    )
    return all(token in text for token in required) and not any(token in text for token in forbidden)


def _operator_skills_are_public_contract_only(path: Path) -> bool:
    if not path.is_file():
        return False
    text = path.read_text(encoding="utf-8", errors="ignore")
    required = (
        "BUILTIN_OPERATOR_SKILLS",
        "p4.builtin_general_table_skill",
        "retrieve_operator_skills",
        "preconditions",
        "postconditions",
        "forbidden_when",
    )
    forbidden = (
        "ground_truth",
        "answer.xlsx",
        "official_benchmark_score",
        "task_id",
        "score_func",
        "eval_script",
    )
    return all(token in text for token in required) and not any(token in text for token in forbidden)


def _experiment_plan_runner_requires_clean_command_bindings(path: Path) -> bool:
    if not path.is_file():
        return False
    text = path.read_text(encoding="utf-8", errors="ignore")
    required = (
        "_command_binding_gate",
        "command_binding_gate = _command_binding_gate(selected_runs)",
        '"requires_clean_command_bindings_for_execution": True',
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
        "--allow-legacy-sdk-fallback",
        "--disable-public-validators",
    )
    return all(token in text for token in required)


def _runner_records_bounded_repair_policy(path: Path) -> bool:
    if not path.is_file():
        return False
    text = path.read_text(encoding="utf-8", errors="ignore")
    required = (
        "repair_policy",
        "repair_attempt_count",
        "max_repair_attempts",
        "public_repair_signal_present",
        "runtime_error_repair_signal",
        "bounded_repair_policy_satisfied",
        "must_not_use_official_benchmark_score",
        "not official_score_driven_repair",
    )
    return all(token in text for token in required)


def _completion_audit_checks_bounded_repair_governance(path: Path) -> bool:
    if not path.is_file():
        return False
    text = path.read_text(encoding="utf-8", errors="ignore")
    required = (
        "bounded_repair_policy_violation_count",
        "rows_with_bounded_repair_violations",
        "_agent_row_gate",
        "bounded_repair_violations == 0",
    )
    return all(token in text for token in required)


def _workflow_search_keeps_holdout_out_of_selection(path: Path) -> bool:
    if not path.is_file():
        return False
    text = path.read_text(encoding="utf-8", errors="ignore")
    required = (
        "DEFAULT_SELECTION_SPLITS",
        "DEFAULT_HOLDOUT_SPLIT",
        "holdout split must not be part of workflow selection splits",
        '"holdout_used_for_selection": False',
        "selection_splits",
        "holdout_split",
        "_candidate_rows(rows, selection_splits)",
    )
    forbidden = (
        '"holdout_used_for_selection": True',
    )
    return all(token in text for token in required) and not any(token in text for token in forbidden)


def _agent_runtime_contract_enforced(
    *,
    runtime_contract_path: Path,
    runner_path: Path,
    sdk_nodes_path: Path,
) -> bool:
    if not runtime_contract_path.is_file() or not runner_path.is_file() or not sdk_nodes_path.is_file():
        return False
    runtime_text = runtime_contract_path.read_text(encoding="utf-8", errors="ignore")
    runner_text = runner_path.read_text(encoding="utf-8", errors="ignore")
    sdk_text = sdk_nodes_path.read_text(encoding="utf-8", errors="ignore")
    runtime_required = (
        "RUNTIME_STAGE_CONTRACTS",
        "NODE_STAGE_MAP",
        "build_agent_runtime_contract",
        "runtime_context_for_node",
        '"planner"',
        '"executor"',
        '"verifier"',
        '"repair"',
        "public_contract_only",
        "official_evaluator_visible",
        "official_benchmark_score",
        "hidden_answer",
        "ground_truth",
    )
    runner_required = (
        "build_agent_runtime_contract",
        "agent_runtime_contract=agent_runtime_contract",
        '"agent_runtime_contract_present"',
        '"agent_runtime_stage_sequence"',
    )
    sdk_required = (
        "runtime_context_for_node",
        '"agent_runtime_context"',
        "state.get(\"agent_runtime_contract\", {})",
    )
    workflow_text = (runtime_contract_path.parent / "workflow.py").read_text(
        encoding="utf-8",
        errors="ignore",
    )
    workflow_required = (
        '"agent_runtime_contract": state.get("agent_runtime_contract", {})',
        "Agent runtime contract:",
    )
    return (
        all(token in runtime_text for token in runtime_required)
        and all(token in runner_text for token in runner_required)
        and all(token in sdk_text for token in sdk_required)
        and all(token in workflow_text for token in workflow_required)
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Static source guard for clean processing baseline invariants.")
    parser.add_argument("--repo-root", default=".")
    parser.add_argument("--output")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    report = build_source_guard_report(args.repo_root)
    if args.output:
        output = Path(args.output)
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open("w", encoding="utf-8") as handle:
            write_source_guard_report(report, handle)
    else:
        write_source_guard_report(report, handle=__import__("sys").stdout)
    return 0 if report["status"] == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
