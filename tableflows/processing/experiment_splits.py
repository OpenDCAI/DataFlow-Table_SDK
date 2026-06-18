from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any


DEFAULT_SPLIT_RATIOS = {
    "train": 0.6,
    "inner_validation": 0.2,
    "outer_holdout": 0.2,
}


def build_split_manifest(
    *,
    dataset_root: str | Path,
    dataset_name: str | None = None,
    seed: str = "dataflow-table-p5-v1",
    folds: int = 5,
    split_ratios: dict[str, float] | None = None,
) -> dict[str, Any]:
    root = Path(dataset_root).expanduser().resolve()
    if not root.is_dir():
        raise NotADirectoryError(f"dataset_root is not a directory: {root}")
    if folds <= 0:
        raise ValueError(f"folds must be positive, got {folds}")
    ratios = split_ratios or DEFAULT_SPLIT_RATIOS
    _validate_ratios(ratios)
    tasks = _discover_public_tasks(root)
    ordered = sorted(tasks, key=lambda task: _stable_hash(f"{seed}:{task['task_id']}"))
    splits = _assign_splits(ordered, ratios)
    fold_assignments = {
        item["task_id"]: _stable_hash_int(f"{seed}:fold:{item['task_id']}") % folds
        for item in ordered
    }
    records = []
    for split_name, split_tasks in splits.items():
        for task in split_tasks:
            records.append(
                {
                    **task,
                    "split": split_name,
                    "fold": fold_assignments[task["task_id"]],
                }
            )
    records.sort(key=lambda item: (item["split"], item["fold"], item["task_id"]))
    counts = {
        split_name: len(split_tasks)
        for split_name, split_tasks in splits.items()
    }
    fold_counts: dict[str, int] = {}
    for record in records:
        key = str(record["fold"])
        fold_counts[key] = fold_counts.get(key, 0) + 1
    return {
        "schema_version": "p5.split_manifest.v1",
        "dataset_name": dataset_name or root.name,
        "dataset_root": str(root),
        "seed": seed,
        "fold_count": folds,
        "split_ratios": ratios,
        "task_count": len(tasks),
        "split_counts": counts,
        "fold_counts": dict(sorted(fold_counts.items(), key=lambda item: int(item[0]))),
        "records": records,
        "guardrails": {
            "uses_task_ids_only": True,
            "reads_eval_or_answer_files": False,
            "official_scores_available_to_splitter": False,
        },
    }


def _discover_public_tasks(root: Path) -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = []
    for task_meta in sorted(root.rglob("task_meta.json")):
        task_dir = task_meta.parent
        raw_dir = task_dir / "raw"
        if not raw_dir.is_dir():
            continue
        task_id = task_dir.name
        tasks.append(
            {
                "task_id": task_id,
                "relative_task_dir": str(task_dir.relative_to(root)),
                "raw_file_count": len([path for path in raw_dir.iterdir() if path.is_file()]),
            }
        )
    return tasks


def _assign_splits(
    ordered_tasks: list[dict[str, Any]],
    ratios: dict[str, float],
) -> dict[str, list[dict[str, Any]]]:
    total = len(ordered_tasks)
    train_end = int(round(total * ratios["train"]))
    inner_end = train_end + int(round(total * ratios["inner_validation"]))
    if inner_end > total:
        inner_end = total
    return {
        "train": ordered_tasks[:train_end],
        "inner_validation": ordered_tasks[train_end:inner_end],
        "outer_holdout": ordered_tasks[inner_end:],
    }


def _validate_ratios(ratios: dict[str, float]) -> None:
    required = {"train", "inner_validation", "outer_holdout"}
    if set(ratios) != required:
        raise ValueError(f"split ratios must contain exactly {sorted(required)}")
    total = sum(float(value) for value in ratios.values())
    if abs(total - 1.0) > 1e-9:
        raise ValueError(f"split ratios must sum to 1.0, got {total}")
    if any(float(value) < 0 for value in ratios.values()):
        raise ValueError("split ratios must be non-negative")


def _stable_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _stable_hash_int(text: str) -> int:
    return int(_stable_hash(text), 16)


def write_split_manifest(manifest: dict[str, Any], output_path: str | Path) -> str:
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    return str(path)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build deterministic public train/validation/holdout splits.")
    parser.add_argument("dataset_root", help="Dataset root containing task directories with task_meta.json and raw/.")
    parser.add_argument("--dataset-name", help="Name to write into the manifest.")
    parser.add_argument("--seed", default="dataflow-table-p5-v1", help="Stable split seed.")
    parser.add_argument("--folds", type=int, default=5, help="Number of CV folds.")
    parser.add_argument("--output", help="Optional manifest output JSON path.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    manifest = build_split_manifest(
        dataset_root=args.dataset_root,
        dataset_name=args.dataset_name,
        seed=args.seed,
        folds=args.folds,
    )
    if args.output:
        write_split_manifest(manifest, args.output)
    else:
        print(json.dumps(manifest, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
