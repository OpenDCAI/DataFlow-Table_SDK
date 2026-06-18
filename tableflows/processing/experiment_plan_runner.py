from __future__ import annotations

import argparse
import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from tableflows.processing.experiment_checkpoint import build_checkpoint_manifest, write_checkpoint_manifest
from tableflows.processing.experiment_report import build_ablation_report, _write_report
from tableflows.processing.production_review import build_production_review, _write_review
from tableflows.processing.source_guard import current_git_provenance


LAB_API_ENV_KEYS = ("DF_API_KEY", "QDF_API_KEY")
DISALLOWED_PERSONAL_KEY_ENV_KEYS = (
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
)


def load_plan(path: str | Path) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def select_plan_runs(
    plan: dict[str, Any],
    *,
    run_id: str | list[str] | None = None,
    split: str | None = None,
    preset: str | None = None,
    model: str | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    runs = []
    run_ids = {str(item) for item in run_id} if isinstance(run_id, list) else ({str(run_id)} if run_id else set())
    for run in plan.get("runs", []) or []:
        if not isinstance(run, dict):
            continue
        if run_ids and str(run.get("run_id")) not in run_ids:
            continue
        if split and run.get("split") != split:
            continue
        if preset and run.get("workflow_preset") != preset:
            continue
        if model and run.get("model") != model:
            continue
        runs.append(run)
    return runs[:limit] if limit is not None else runs


def build_preflight_report(
    *,
    plan_path: str | Path,
    selected_runs: list[dict[str, Any]],
    execute: bool,
    env: dict[str, str] | None = None,
    source_guard_paths: list[str | Path] | None = None,
) -> dict[str, Any]:
    current_env, project_env_loaded = _effective_env(env)
    lab_keys_present = [key for key in LAB_API_ENV_KEYS if current_env.get(key)]
    personal_keys_present = [key for key in DISALLOWED_PERSONAL_KEY_ENV_KEYS if current_env.get(key)]
    api_allowed = bool(lab_keys_present) and not personal_keys_present
    source_guard = _source_guard_gate(source_guard_paths or [])
    strict_sdk_gate = _strict_sdk_gate(selected_runs)
    command_binding_gate = _command_binding_gate(selected_runs)
    execution_allowed = (
        api_allowed
        and bool(source_guard.get("execution_allowed", False))
        and bool(strict_sdk_gate.get("execution_allowed", False))
        and bool(command_binding_gate.get("execution_allowed", False))
    )
    return {
        "schema_version": "p5.experiment_plan_preflight.v1",
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "plan_path": str(plan_path),
        "execute_requested": execute,
        "execution_allowed": execution_allowed,
        "selected_run_count": len(selected_runs),
        "selected_run_ids": [str(run.get("run_id")) for run in selected_runs],
        "selected_strict_claude_sdk_node_count": sum(
            int(bool(run.get("strict_claude_sdk_nodes", False)))
            for run in selected_runs
        ),
        "git": _git_metadata(),
        "api_guard": {
            "project_env_checked": env is None,
            "project_env_loaded": project_env_loaded,
            "lab_api_key_present": bool(lab_keys_present),
            "lab_api_key_env_names": lab_keys_present,
            "personal_key_env_names_present": personal_keys_present,
            "execution_allowed": api_allowed,
            "reason": _api_guard_reason(lab_keys_present, personal_keys_present),
        },
        "source_guard": source_guard,
        "strict_sdk_gate": strict_sdk_gate,
        "command_binding_gate": command_binding_gate,
        "guardrails": {
            "requires_lab_api_for_execution": True,
            "requires_no_personal_api_key_for_execution": True,
            "requires_source_guard_for_execution": True,
            "requires_strict_sdk_nodes_for_execution": True,
            "requires_clean_command_bindings_for_execution": True,
        },
        "commands": [
            {
                "run_id": run.get("run_id"),
                "command": run.get("command", []),
            }
            for run in selected_runs
        ],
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


def execute_plan_runs(
    *,
    plan_path: str | Path,
    selected_runs: list[dict[str, Any]],
    env: dict[str, str] | None = None,
    cwd: str | Path | None = None,
) -> list[dict[str, Any]]:
    results = []
    for run in selected_runs:
        command = run.get("command", [])
        if not isinstance(command, list) or not command:
            results.append({"run_id": run.get("run_id"), "status": "error", "error": "empty command"})
            continue
        started = datetime.now(timezone.utc)
        completed = subprocess.run(
            [str(item) for item in command],
            cwd=str(cwd) if cwd else None,
            env=env,
            text=True,
            capture_output=True,
        )
        finished = datetime.now(timezone.utc)
        results.append(
            {
                "run_id": run.get("run_id"),
                "status": "success" if completed.returncode == 0 else "error",
                "returncode": completed.returncode,
                "started_at_utc": started.isoformat(),
                "finished_at_utc": finished.isoformat(),
                "stdout_tail": completed.stdout[-4000:],
                "stderr_tail": completed.stderr[-4000:],
                "plan_path": str(plan_path),
            }
        )
    return results


def expected_outcomes_dirs(
    *,
    selected_runs: list[dict[str, Any]],
    outcomes_root: str | Path = "outcomes",
) -> list[str]:
    root = Path(outcomes_root)
    dirs = []
    for run in selected_runs:
        output_path = str(run.get("output_path") or "")
        model = str(run.get("model") or "")
        dataset_label = _slug_path_label(str(run.get("input_path") or run.get("dataset_name") or "dataset"))
        if output_path and model:
            dirs.append(str(root / f"{output_path}_{model}_{dataset_label}_rag"))
    return dirs


def write_post_run_reports(
    *,
    plan_path: str | Path,
    selected_runs: list[dict[str, Any]],
    report_dir: str | Path,
    preflight_path: str | Path | None = None,
    results_path: str | Path | None = None,
    outcomes_root: str | Path = "outcomes",
) -> dict[str, str]:
    output_dir = Path(report_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    plan = load_plan(plan_path)
    split_manifest = plan.get("split_manifest")
    outcomes_dirs = expected_outcomes_dirs(selected_runs=selected_runs, outcomes_root=outcomes_root)
    ablation = build_ablation_report(
        outcomes_dirs=outcomes_dirs,
        plan_path=plan_path,
        outcomes_root=outcomes_root,
    )

    ablation_json = output_dir / "ablation_report.json"
    ablation_json.write_text(json.dumps(ablation, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    ablation_markdown = output_dir / "ablation_report.md"
    with ablation_markdown.open("w", encoding="utf-8") as handle:
        _write_report(ablation, "markdown", handle)

    report_paths: list[str | Path] = [ablation_json, ablation_markdown]
    review_paths: list[str | Path] = []
    for index, outcomes_dir in enumerate(outcomes_dirs, start=1):
        review_json = output_dir / f"production_review_{index}.json"
        review_markdown = output_dir / f"production_review_{index}.md"
        try:
            review = build_production_review(outcomes_dir=outcomes_dir)
        except Exception as exc:
            review = {
                "schema_version": "p6.production_review.v1",
                "outcomes_dir": outcomes_dir,
                "status": "error",
                "error": repr(exc),
            }
        review_json.write_text(json.dumps(review, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
        with review_markdown.open("w", encoding="utf-8") as handle:
            _write_review(review, "markdown", handle)
        review_paths.extend([review_json, review_markdown])
    report_paths.extend(review_paths)
    if results_path:
        report_paths.append(results_path)
    preflights = [preflight_path] if preflight_path else []
    checkpoint = build_checkpoint_manifest(
        checkpoint_name=f"{Path(plan_path).stem}_post_run",
        split_manifest_path=split_manifest,
        experiment_plan_path=plan_path,
        preflight_paths=preflights,
        outcomes_dirs=outcomes_dirs,
        report_paths=report_paths,
        notes="Post-run offline report bundle generated by experiment_plan_runner.",
    )
    checkpoint_path = output_dir / "checkpoint.json"
    write_checkpoint_manifest(checkpoint, checkpoint_path)
    return {
        "ablation_report_json": str(ablation_json),
        "ablation_report_markdown": str(ablation_markdown),
        "checkpoint": str(checkpoint_path),
        "production_reviews": [str(path) for path in review_paths],
    }


def _api_guard_reason(lab_keys_present: list[str], personal_keys_present: list[str]) -> str:
    if personal_keys_present:
        return "personal API key environment variables are present; refusing execution"
    if not lab_keys_present:
        return "no lab API key environment variable is present"
    return "lab API key present and no personal key env vars detected"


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
        reason = "no source guard report is listed for this experiment plan"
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


def _strict_sdk_gate(selected_runs: list[dict[str, Any]]) -> dict[str, Any]:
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


def _command_binding_gate(selected_runs: list[dict[str, Any]]) -> dict[str, Any]:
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
        mismatches = []
        run_id = str(run.get("run_id") or "")
        experiment_run_id = _command_value(command, "--experiment-run-id")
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


def _slug_path_label(value: str) -> str:
    label = Path(str(value)).name or str(value)
    return "".join(ch if ch.isalnum() or ch in {"-", "_"} else "_" for ch in label)


def _git_metadata() -> dict[str, Any]:
    def run_git(args: list[str]) -> str:
        try:
            result = subprocess.run(["git", *args], text=True, capture_output=True, check=False)
            return result.stdout.strip()
        except Exception:
            return ""

    return {
        "commit": run_git(["rev-parse", "HEAD"]),
        "status_short": run_git(["status", "--short"]),
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Preflight and optionally execute processing experiment plan runs.")
    parser.add_argument("plan_path")
    parser.add_argument("--run-id", action="append")
    parser.add_argument("--split", choices=["train", "inner_validation", "outer_holdout"])
    parser.add_argument("--preset")
    parser.add_argument("--model")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--execute", action="store_true", help="Execute selected runs after API-key guard passes.")
    parser.add_argument(
        "--source-guard",
        action="append",
        help="Path to a passing source guard report required before execution.",
    )
    parser.add_argument("--preflight-output", help="Optional path for the preflight report JSON.")
    parser.add_argument("--results-output", help="Optional path for execution results JSON.")
    parser.add_argument("--post-run-report-dir", help="Optional directory for offline ablation report and checkpoint.")
    parser.add_argument("--outcomes-root", default="outcomes", help="Outcomes root used by post-run reports.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    plan = load_plan(args.plan_path)
    selected_runs = select_plan_runs(
        plan,
        run_id=args.run_id,
        split=args.split,
        preset=args.preset,
        model=args.model,
        limit=args.limit,
    )
    preflight = build_preflight_report(
        plan_path=args.plan_path,
        selected_runs=selected_runs,
        execute=args.execute,
        source_guard_paths=args.source_guard,
    )
    preflight_output = args.preflight_output
    if args.post_run_report_dir and not preflight_output:
        preflight_output = str(Path(args.post_run_report_dir) / "preflight.json")
    if preflight_output:
        _write_json(preflight, preflight_output)
    else:
        print(json.dumps(preflight, indent=2, ensure_ascii=False))

    if not args.execute:
        if args.post_run_report_dir:
            write_post_run_reports(
                plan_path=args.plan_path,
                selected_runs=selected_runs,
                report_dir=args.post_run_report_dir,
                preflight_path=preflight_output,
                outcomes_root=args.outcomes_root,
            )
        return 0
    if not preflight["execution_allowed"]:
        if args.post_run_report_dir:
            write_post_run_reports(
                plan_path=args.plan_path,
                selected_runs=selected_runs,
                report_dir=args.post_run_report_dir,
                preflight_path=preflight_output,
                outcomes_root=args.outcomes_root,
            )
        return 2
    results = execute_plan_runs(plan_path=args.plan_path, selected_runs=selected_runs, cwd=Path.cwd())
    results_output = args.results_output
    if args.post_run_report_dir and not results_output:
        results_output = str(Path(args.post_run_report_dir) / "results.json")
    if results_output:
        _write_json(results, results_output)
    else:
        print(json.dumps(results, indent=2, ensure_ascii=False))
    if args.post_run_report_dir:
        write_post_run_reports(
            plan_path=args.plan_path,
            selected_runs=selected_runs,
            report_dir=args.post_run_report_dir,
            preflight_path=preflight_output,
            results_path=results_output,
            outcomes_root=args.outcomes_root,
        )
    return 0 if all(result.get("status") == "success" for result in results) else 1


def _write_json(data: Any, output_path: str | Path) -> None:
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    raise SystemExit(main())
