from __future__ import annotations

import argparse
import json
import shutil
import uuid
from pathlib import Path
from typing import Any

from processing_sdk_cc.internal.bench.spreadsheetbench_v2_adapter import (
    SPREADSHEETBENCH_V2_SUITES,
    SpreadsheetBenchV2LayoutError,
    build_spreadsheetbench_v2_manifest,
)
from processing_sdk_cc.internal.bench.spreadsheetbench_v2_offline_scorer import public_task_id


PUBLIC_TASK_SCHEMA = "spreadsheetbench_v2.public_task.v1"


def public_task_metadata(instruction: str) -> dict[str, Any]:
    return {
        "schema_version": PUBLIC_TASK_SCHEMA,
        "instruction": instruction.rstrip(),
    }


def _assert_public_task_dir(task_dir: Path) -> None:
    for path in task_dir.rglob("*"):
        if path.is_symlink():
            raise SpreadsheetBenchV2LayoutError(f"Public task directory contains a symlink: {path}")
    expected_files = {"raw/input.xlsx", "task_meta.json"}
    actual_files = {
        path.relative_to(task_dir).as_posix()
        for path in task_dir.rglob("*")
        if path.is_file()
    }
    if actual_files != expected_files:
        raise SpreadsheetBenchV2LayoutError(
            f"Public task directory violates allowlist; unexpected={sorted(actual_files - expected_files)}, "
            f"missing={sorted(expected_files - actual_files)}"
        )
    metadata = json.loads((task_dir / "task_meta.json").read_text(encoding="utf-8"))
    if metadata != public_task_metadata(str(metadata.get("instruction") or "")):
        raise SpreadsheetBenchV2LayoutError(f"Public task metadata contains non-public fields: {task_dir}")


def assert_public_task_root_isolated(public_root: str | Path) -> None:
    root = Path(public_root)
    if not root.is_dir() or root.is_symlink():
        raise SpreadsheetBenchV2LayoutError(f"Invalid public task root: {root}")
    task_dirs = sorted(path for path in root.iterdir() if path.is_dir())
    if not task_dirs:
        raise SpreadsheetBenchV2LayoutError(f"Public task root contains no task directories: {root}")
    for task_dir in task_dirs:
        if task_dir.is_symlink():
            raise SpreadsheetBenchV2LayoutError(f"Public task root contains a symlink: {task_dir}")
        _assert_public_task_dir(task_dir)
    unexpected = [path.name for path in root.iterdir() if not path.is_dir()]
    if unexpected:
        raise SpreadsheetBenchV2LayoutError(f"Public task root contains unexpected top-level files: {unexpected}")


def dry_run_statistics(source_root: str | Path) -> dict[str, Any]:
    manifest = build_spreadsheetbench_v2_manifest(source_root)
    counts = manifest.counts_by_suite()
    return {
        "source_root": str(manifest.source_root),
        "task_count": len(manifest.tasks),
        "counts_by_suite": {suite: counts.get(suite, 0) for suite in SPREADSHEETBENCH_V2_SUITES},
        "scorable_task_count": sum(1 for task in manifest.tasks if task.suite != "Visualization"),
        "unscored_visualization_task_count": sum(1 for task in manifest.tasks if task.suite == "Visualization"),
        "layout_statistics": manifest.layout_statistics(),
    }


def build_public_task_root(source_root: str | Path, output_root: str | Path) -> dict[str, Any]:
    manifest = build_spreadsheetbench_v2_manifest(source_root)
    destination = Path(output_root).expanduser()
    if destination.exists():
        raise FileExistsError(f"Refusing to reuse existing public task root: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = destination.parent / f".{destination.name}.staging-{uuid.uuid4().hex}"
    try:
        staging.mkdir()
        for task in manifest.tasks:
            task_dir = staging / public_task_id(task.suite, task.source_id)
            raw_dir = task_dir / "raw"
            raw_dir.mkdir(parents=True)
            shutil.copy2(task.public_input_path, raw_dir / "input.xlsx")
            (task_dir / "task_meta.json").write_text(
                json.dumps(public_task_metadata(task.instruction), ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            _assert_public_task_dir(task_dir)
        assert_public_task_root_isolated(staging)
        staging.rename(destination)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return {**dry_run_statistics(source_root), "output_root": str(destination.resolve())}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Build public-only standardized SpreadsheetBench v2 tasks.")
    parser.add_argument("--source-root", required=True, help="Official SpreadsheetBench v2 root containing suite dataset.json files.")
    parser.add_argument("--output-root", default="", help="Destination public task root; required unless --dry-run is set.")
    parser.add_argument("--dry-run", action="store_true", help="Validate official data and print task statistics without writing tasks.")
    return parser


def main() -> None:
    args = build_parser().parse_args()
    if args.dry_run:
        if args.output_root:
            raise SystemExit("--output-root cannot be combined with --dry-run")
        result = dry_run_statistics(args.source_root)
    else:
        if not args.output_root:
            raise SystemExit("--output-root is required unless --dry-run is set")
        result = build_public_task_root(args.source_root, args.output_root)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
