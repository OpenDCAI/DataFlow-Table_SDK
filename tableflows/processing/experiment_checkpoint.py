from __future__ import annotations

import argparse
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable


def build_checkpoint_manifest(
    *,
    checkpoint_name: str,
    split_manifest_path: str | Path | None = None,
    experiment_plan_path: str | Path | None = None,
    preflight_paths: list[str | Path] | None = None,
    inventory_paths: list[str | Path] | None = None,
    outcomes_dirs: list[str | Path] | None = None,
    report_paths: list[str | Path] | None = None,
    test_commands: list[str] | None = None,
    notes: str | None = None,
) -> dict[str, Any]:
    split_manifest = _load_optional_json(split_manifest_path)
    experiment_plan = _load_optional_json(experiment_plan_path)
    preflights = [_load_json_record(path) for path in preflight_paths or []]
    inventories = [_load_json_record(path) for path in inventory_paths or []]
    reports = [_file_record(path) for path in report_paths or []]
    outcomes = [_outcomes_record(path) for path in outcomes_dirs or []]

    return {
        "schema_version": "p6.experiment_checkpoint.v1",
        "checkpoint_name": checkpoint_name,
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "git": _git_metadata(),
        "guardrails": {
            "offline_manifest_only": True,
            "model_calls_performed": False,
            "requires_lab_api_for_execution": _plan_requires_lab_api(experiment_plan),
            "strict_sdk_nodes_default": _strict_sdk_default(experiment_plan),
            "official_evaluator_score_drives_repair": _official_repair_flag(experiment_plan),
            "contains_hidden_or_evaluator_feedback": _hidden_feedback_flag(experiment_plan),
        },
        "split_manifest": _split_record(split_manifest_path, split_manifest),
        "experiment_plan": _plan_record(experiment_plan_path, experiment_plan),
        "preflights": preflights,
        "dataset_inventories": inventories,
        "outcomes": outcomes,
        "reports": reports,
        "test_commands": test_commands or [],
        "notes": notes or "",
        "artifact_hashes": _artifact_hashes(
            [
                split_manifest_path,
                experiment_plan_path,
                *(preflight_paths or []),
                *(inventory_paths or []),
                *(report_paths or []),
            ]
        ),
    }


def _load_optional_json(path: str | Path | None) -> dict[str, Any]:
    if not path:
        return {}
    return _read_json(Path(path))


def _load_json_record(path: str | Path) -> dict[str, Any]:
    item = _file_record(path)
    try:
        item["json"] = _read_json(Path(path))
    except Exception as exc:
        item["load_error"] = repr(exc)
    return item


def _read_json(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else {"value": data}


def _split_record(path: str | Path | None, data: dict[str, Any]) -> dict[str, Any]:
    if not path:
        return {}
    return {
        **_file_record(path),
        "dataset_name": data.get("dataset_name"),
        "task_count": data.get("task_count"),
        "split_counts": data.get("split_counts", {}),
        "fold_count": data.get("fold_count"),
        "guardrails": data.get("guardrails", {}),
    }


def _plan_record(path: str | Path | None, data: dict[str, Any]) -> dict[str, Any]:
    if not path:
        return {}
    return {
        **_file_record(path),
        "dataset_name": data.get("dataset_name"),
        "models": data.get("models", []),
        "workflow_presets": data.get("workflow_presets", []),
        "splits": data.get("splits", []),
        "folds": data.get("folds", []),
        "run_count": data.get("run_count"),
        "guardrails": data.get("guardrails", {}),
    }


def _outcomes_record(path: str | Path) -> dict[str, Any]:
    root = Path(path)
    run_summaries = sorted(root.rglob("run_summary.json")) if root.exists() else []
    return {
        "path": str(root),
        "exists": root.exists(),
        "run_summary_count": len(run_summaries),
        "run_summary_hashes": _artifact_hashes(run_summaries),
    }


def _file_record(path: str | Path) -> dict[str, Any]:
    item = Path(path)
    return {
        "path": str(item),
        "exists": item.exists(),
        "sha256": _file_sha256(item) if item.is_file() else None,
        "size_bytes": item.stat().st_size if item.is_file() else None,
    }


def _artifact_hashes(paths: Iterable[str | Path | None]) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for item in paths:
        if item is None:
            continue
        path = Path(item)
        if path.is_file():
            hashes[str(path)] = _file_sha256(path)
    return dict(sorted(hashes.items()))


def _file_sha256(path: Path) -> str:
    import hashlib

    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _plan_requires_lab_api(plan: dict[str, Any]) -> bool:
    return bool((plan.get("guardrails", {}) or {}).get("requires_lab_api_at_execution", False))


def _strict_sdk_default(plan: dict[str, Any]) -> bool:
    return bool((plan.get("guardrails", {}) or {}).get("strict_sdk_nodes_default", False))


def _official_repair_flag(plan: dict[str, Any]) -> bool:
    return bool((plan.get("guardrails", {}) or {}).get("official_evaluator_score_drives_repair", False))


def _hidden_feedback_flag(plan: dict[str, Any]) -> bool:
    return bool((plan.get("guardrails", {}) or {}).get("contains_hidden_or_evaluator_feedback", False))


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


def write_checkpoint_manifest(manifest: dict[str, Any], output_path: str | Path) -> str:
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    return str(path)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build an offline checkpoint manifest for processing experiments.")
    parser.add_argument("--checkpoint-name", required=True)
    parser.add_argument("--split-manifest")
    parser.add_argument("--experiment-plan")
    parser.add_argument("--preflight", nargs="*", default=[])
    parser.add_argument("--inventory", nargs="*", default=[])
    parser.add_argument("--outcomes-dir", nargs="*", default=[])
    parser.add_argument("--report", nargs="*", default=[])
    parser.add_argument("--test-command", action="append", default=[])
    parser.add_argument("--notes", default="")
    parser.add_argument("--output", required=True)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    manifest = build_checkpoint_manifest(
        checkpoint_name=args.checkpoint_name,
        split_manifest_path=args.split_manifest,
        experiment_plan_path=args.experiment_plan,
        preflight_paths=args.preflight,
        inventory_paths=args.inventory,
        outcomes_dirs=args.outcomes_dir,
        report_paths=args.report,
        test_commands=args.test_command,
        notes=args.notes,
    )
    write_checkpoint_manifest(manifest, args.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
