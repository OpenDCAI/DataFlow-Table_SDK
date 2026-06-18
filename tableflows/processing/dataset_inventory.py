from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from tableflows.processing.experiment_splits import build_split_manifest


REQUIRED_SPLITS = ("train", "inner_validation", "outer_holdout")
FORBIDDEN_HOLDOUT_ARTIFACT_TOKENS = (
    "answer",
    "ground_truth",
    "gold",
    "hidden",
    "eval",
    "score_func",
)


def build_dataset_inventory(
    *,
    search_roots: list[str | Path],
    min_tasks: int = 1,
) -> dict[str, Any]:
    datasets = []
    seen: set[Path] = set()
    for root_item in search_roots:
        root = Path(root_item).expanduser().resolve()
        if not root.exists():
            datasets.append(
                {
                    "path": str(root),
                    "exists": False,
                    "valid_processing_dataset": False,
                    "task_count": 0,
                    "reason": "search root does not exist",
                }
            )
            continue
        candidates = _candidate_dataset_roots(root)
        for candidate in candidates:
            if candidate in seen:
                continue
            seen.add(candidate)
            record = inspect_dataset_root(candidate)
            if record["task_count"] >= min_tasks or record["valid_processing_dataset"]:
                datasets.append(record)
    datasets.sort(key=lambda item: (not item.get("valid_processing_dataset", False), item.get("path", "")))
    return {
        "schema_version": "p5.dataset_inventory.v1",
        "search_roots": [str(Path(item).expanduser()) for item in search_roots],
        "dataset_count": len(datasets),
        "valid_dataset_count": sum(int(item.get("valid_processing_dataset", False)) for item in datasets),
        "known_benchmark_dataset_count": sum(
            int(item.get("valid_processing_dataset", False) and item.get("dataset_role") == "known_benchmark")
            for item in datasets
        ),
        "external_holdout_candidate_count": sum(
            int(
                item.get("valid_processing_dataset", False)
                and item.get("dataset_role") == "external_holdout_candidate"
            )
            for item in datasets
        ),
        "external_holdout_ready_count": sum(
            int(item.get("external_holdout_ready", False))
            for item in datasets
        ),
        "datasets": datasets,
        "guardrails": {
            "reads_public_task_metadata_only": True,
            "reads_eval_or_answer_files": False,
            "model_calls_performed": False,
        },
    }


def inspect_dataset_root(dataset_root: str | Path) -> dict[str, Any]:
    root = Path(dataset_root).expanduser().resolve()
    if not root.exists():
        return {
            "path": str(root),
            "exists": False,
            "dataset_name": root.name,
            "valid_processing_dataset": False,
            "task_count": 0,
            "reason": "dataset root does not exist",
        }
    task_records = _discover_public_task_records(root)
    task_count = len(task_records)
    can_split = task_count > 0
    dataset_role = _dataset_role(root.name)
    split_preview = {}
    if can_split:
        split_manifest = build_split_manifest(
            dataset_root=root,
            dataset_name=root.name,
            seed="inventory-preview",
        )
        split_preview = {
            key: value
            for key, value in split_manifest.items()
            if key in {"task_count", "split_counts", "fold_count"}
        }
    forbidden_artifacts = _forbidden_holdout_artifacts(root)
    split_ready = _split_preview_ready(split_preview)
    external_ready = (
        can_split
        and dataset_role == "external_holdout_candidate"
        and split_ready
        and not forbidden_artifacts
    )
    return {
        "path": str(root),
        "exists": True,
        "dataset_name": root.name,
        "dataset_role": dataset_role,
        "known_benchmark_dataset": dataset_role == "known_benchmark",
        "external_holdout_candidate": dataset_role == "external_holdout_candidate",
        "valid_processing_dataset": can_split,
        "task_count": task_count,
        "task_id_examples": [record["task_id"] for record in task_records[:5]],
        "raw_file_count_total": sum(int(record.get("raw_file_count", 0)) for record in task_records),
        "forbidden_artifact_count": len(forbidden_artifacts),
        "forbidden_artifact_examples": forbidden_artifacts[:10],
        "can_generate_split_manifest": can_split,
        "split_preview_ready": split_ready,
        "split_preview": split_preview,
        "external_holdout_ready": external_ready,
        "external_holdout_contract": {
            "non_benchmark_dataset": dataset_role == "external_holdout_candidate",
            "public_task_metadata_only": True,
            "no_forbidden_answer_or_eval_artifacts": not forbidden_artifacts,
            "requires_non_empty_train_inner_outer": True,
            "split_preview_ready": split_ready,
        },
        "reason": "ok" if can_split else "no task_meta.json with sibling raw directory found",
    }


def _dataset_role(dataset_name: str) -> str:
    normalized = "".join(ch.lower() for ch in str(dataset_name) if ch.isalnum())
    known = (
        "ritbench",
        "spreadsheetbench",
        "spreadsheetbenchverified",
    )
    if any(item in normalized for item in known):
        return "known_benchmark"
    return "external_holdout_candidate"


def _candidate_dataset_roots(root: Path) -> list[Path]:
    if _has_direct_public_tasks(root):
        return [root]
    candidates = []
    for child in sorted(root.iterdir()) if root.is_dir() else []:
        if child.is_dir() and _has_direct_public_tasks(child):
            candidates.append(child.resolve())
    return candidates


def _has_direct_public_tasks(root: Path) -> bool:
    if not root.is_dir():
        return False
    for child in root.iterdir():
        if child.is_dir() and (child / "task_meta.json").is_file() and (child / "raw").is_dir():
            return True
    return False


def _discover_public_task_records(root: Path) -> list[dict[str, Any]]:
    records = []
    for task_meta in sorted(root.rglob("task_meta.json")):
        task_dir = task_meta.parent
        raw_dir = task_dir / "raw"
        if not raw_dir.is_dir():
            continue
        records.append(
            {
                "task_id": task_dir.name,
                "relative_task_dir": str(task_dir.relative_to(root)),
                "raw_file_count": len([path for path in raw_dir.iterdir() if path.is_file()]),
            }
        )
    return records


def _forbidden_holdout_artifacts(root: Path) -> list[str]:
    if not root.is_dir():
        return []
    examples = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        normalized = "".join(ch.lower() if ch.isalnum() else "_" for ch in path.name)
        if any(token in normalized for token in FORBIDDEN_HOLDOUT_ARTIFACT_TOKENS):
            examples.append(str(path.relative_to(root)))
    return examples


def _split_preview_ready(split_preview: dict[str, Any]) -> bool:
    counts = split_preview.get("split_counts", {}) if isinstance(split_preview, dict) else {}
    if not isinstance(counts, dict):
        return False
    return all(int(counts.get(split, 0) or 0) > 0 for split in REQUIRED_SPLITS)


def write_dataset_inventory(inventory: dict[str, Any], output_path: str | Path) -> str:
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(inventory, indent=2, ensure_ascii=False), encoding="utf-8")
    return str(path)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Inventory public processing benchmark dataset roots.")
    parser.add_argument("search_roots", nargs="+")
    parser.add_argument("--min-tasks", type=int, default=1)
    parser.add_argument("--output")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    inventory = build_dataset_inventory(search_roots=args.search_roots, min_tasks=args.min_tasks)
    if args.output:
        write_dataset_inventory(inventory, args.output)
    else:
        print(json.dumps(inventory, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
