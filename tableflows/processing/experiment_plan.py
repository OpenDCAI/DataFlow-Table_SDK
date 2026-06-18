from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any


DEFAULT_ABLATION_PRESETS = [
    "agent_only",
    "agent_grounding",
    "agent_grounding_plan",
    "agent_grounding_validators",
    "trusted_full",
]


def build_experiment_plan(
    *,
    dataset_name: str,
    input_path: str,
    split_manifest: str | Path,
    models: list[str],
    presets: list[str] | None = None,
    splits: list[str] | None = None,
    folds: list[int | None] | None = None,
    claude_sdk_nodes: str = "generator,debugger",
    strict_claude_sdk_nodes: bool = True,
    output_prefix: str = "clean_ablation",
    trajectory_dir: str = "./trajectories",
    plan_path: str | None = None,
) -> dict[str, Any]:
    preset_list = presets or DEFAULT_ABLATION_PRESETS
    split_list = splits or ["train", "inner_validation", "outer_holdout"]
    fold_list = folds or [None]
    runs: list[dict[str, Any]] = []
    for model in models:
        for preset in preset_list:
            for split in split_list:
                for fold in fold_list:
                    run_id = _run_id(
                        dataset_name=dataset_name,
                        model=model,
                        preset=preset,
                        split=split,
                        fold=fold,
                    )
                    output_path = f"{output_prefix}_{run_id}"
                    command = _command(
                        input_path=input_path,
                        model=model,
                        workflow_preset=preset,
                        split_manifest=str(split_manifest),
                        split=split,
                        fold=fold,
                        claude_sdk_nodes=claude_sdk_nodes,
                        strict_claude_sdk_nodes=strict_claude_sdk_nodes,
                        output_path=output_path,
                        trajectory_dir=trajectory_dir,
                        experiment_plan=plan_path,
                        experiment_run_id=run_id,
                    )
                    runs.append(
                        {
                            "run_id": run_id,
                            "dataset_name": dataset_name,
                            "input_path": input_path,
                            "model": model,
                            "workflow_preset": preset,
                            "split_manifest": str(split_manifest),
                            "split": split,
                            "fold": fold,
                            "claude_sdk_nodes": claude_sdk_nodes,
                            "strict_claude_sdk_nodes": strict_claude_sdk_nodes,
                            "output_path": output_path,
                            "trajectory_dir": trajectory_dir,
                            "command": command,
                        }
                    )
    return {
        "schema_version": "p5.experiment_plan.v1",
        "dataset_name": dataset_name,
        "input_path": input_path,
        "split_manifest": str(split_manifest),
        "models": models,
        "workflow_presets": preset_list,
        "splits": split_list,
        "folds": fold_list,
        "run_count": len(runs),
        "guardrails": {
            "plan_only_no_model_calls": True,
            "requires_lab_api_at_execution": True,
            "contains_hidden_or_evaluator_feedback": False,
            "official_evaluator_score_drives_repair": False,
            "strict_sdk_nodes_default": strict_claude_sdk_nodes,
        },
        "runs": runs,
    }


def _run_id(
    *,
    dataset_name: str,
    model: str,
    preset: str,
    split: str,
    fold: int | None,
) -> str:
    fold_part = "allfolds" if fold is None else f"fold{fold}"
    return "_".join(
        _slug(part)
        for part in [dataset_name, model, preset, split, fold_part]
        if part
    )


def _slug(value: str) -> str:
    return "".join(ch.lower() if ch.isalnum() else "_" for ch in str(value)).strip("_")


def _command(
    *,
    input_path: str,
    model: str,
    workflow_preset: str,
    split_manifest: str,
    split: str,
    fold: int | None,
    claude_sdk_nodes: str,
    strict_claude_sdk_nodes: bool,
    output_path: str,
    trajectory_dir: str,
    experiment_plan: str | None,
    experiment_run_id: str | None,
) -> list[str]:
    command = [
        "python",
        "-m",
        "tableflows.processing.cli",
        "--input-path",
        input_path,
        "--model",
        model,
        "--workflow-preset",
        workflow_preset,
        "--split-manifest",
        split_manifest,
        "--split",
        split,
        "--claude-sdk-nodes",
        claude_sdk_nodes,
        "--output-path",
        output_path,
        "--trajectory-dir",
        trajectory_dir,
    ]
    if experiment_plan:
        command.extend(["--experiment-plan", experiment_plan])
    if experiment_run_id:
        command.extend(["--experiment-run-id", experiment_run_id])
    if strict_claude_sdk_nodes:
        command.append("--strict-claude-sdk-nodes")
    if fold is not None:
        command.extend(["--fold", str(fold)])
    return command


def write_experiment_plan(plan: dict[str, Any], output_path: str | Path) -> str:
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(plan, indent=2, ensure_ascii=False), encoding="utf-8")
    return str(path)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build a reproducible processing ablation experiment plan.")
    parser.add_argument("--dataset-name", required=True)
    parser.add_argument("--input-path", required=True)
    parser.add_argument("--split-manifest", required=True)
    parser.add_argument("--models", nargs="+", required=True)
    parser.add_argument("--presets", nargs="+", default=DEFAULT_ABLATION_PRESETS)
    parser.add_argument(
        "--splits",
        nargs="+",
        default=["train", "inner_validation", "outer_holdout"],
        choices=["train", "inner_validation", "outer_holdout"],
    )
    parser.add_argument("--folds", nargs="*", type=int)
    parser.add_argument("--claude-sdk-nodes", default="generator,debugger")
    parser.add_argument(
        "--allow-legacy-sdk-fallback",
        action="store_true",
        help="Allow selected Claude SDK nodes to fall back to legacy nodes when the adapter fails.",
    )
    parser.add_argument("--output-prefix", default="clean_ablation")
    parser.add_argument("--trajectory-dir", default="./trajectories")
    parser.add_argument("--plan-path", help="Path that will identify this plan in generated run commands.")
    parser.add_argument("--output", help="Optional output JSON path.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    folds = args.folds if args.folds else [None]
    plan = build_experiment_plan(
        dataset_name=args.dataset_name,
        input_path=args.input_path,
        split_manifest=args.split_manifest,
        models=args.models,
        presets=args.presets,
        splits=args.splits,
        folds=folds,
        claude_sdk_nodes=args.claude_sdk_nodes,
        strict_claude_sdk_nodes=not args.allow_legacy_sdk_fallback,
        output_prefix=args.output_prefix,
        trajectory_dir=args.trajectory_dir,
        plan_path=args.plan_path or args.output,
    )
    if args.output:
        write_experiment_plan(plan, args.output)
    else:
        print(json.dumps(plan, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
