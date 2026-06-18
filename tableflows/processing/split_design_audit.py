from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, TextIO


REQUIRED_SPLITS = ("train", "inner_validation", "outer_holdout")


def build_split_design_audit(split_manifest_paths: list[str | Path]) -> dict[str, Any]:
    records = []
    for path in split_manifest_paths:
        item = Path(path)
        record: dict[str, Any] = {"path": str(item), "exists": item.is_file()}
        try:
            manifest = json.loads(item.read_text(encoding="utf-8"))
        except Exception as exc:
            manifest = {}
            record["load_error"] = repr(exc)
        record.update(_audit_manifest(manifest))
        records.append(record)
    fail_count = sum(int(record.get("status") == "fail") for record in records)
    return {
        "schema_version": "p6.split_design_audit.v1",
        "status": "pass" if records and fail_count == 0 else "fail",
        "summary": {
            "manifest_count": len(records),
            "pass_count": len(records) - fail_count,
            "fail_count": fail_count,
        },
        "guardrails": {
            "split_design_only_no_model_calls": True,
            "requires_public_splits": True,
            "requires_outer_holdout": True,
            "requires_cross_validation_folds": True,
        },
        "manifests": records,
    }


def write_split_design_audit(report: dict[str, Any], handle: TextIO) -> None:
    handle.write(json.dumps(report, indent=2, ensure_ascii=False, default=str))
    handle.write("\n")


def _audit_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
    split_counts = manifest.get("split_counts", {}) or {}
    fold_counts = manifest.get("fold_counts", {}) or {}
    task_count = _as_int(manifest.get("task_count"), 0)
    records = manifest.get("records", []) or []
    fold_count = _as_int(manifest.get("fold_count"), 0)
    guardrails = manifest.get("guardrails", {}) or {}
    checks = [
        _check("schema_version", manifest.get("schema_version") == "p5.split_manifest.v1"),
        _check("task_count_positive", task_count > 0),
        _check("split_counts_sum_to_task_count", sum(_as_int(value, 0) for value in split_counts.values()) == task_count),
        _check("required_splits_present", all(split in split_counts for split in REQUIRED_SPLITS)),
        _check("required_splits_non_empty", all(_as_int(split_counts.get(split), 0) > 0 for split in REQUIRED_SPLITS)),
        _check("fold_count_at_least_two", fold_count >= 2),
        _check("fold_counts_sum_to_task_count", sum(_as_int(value, 0) for value in fold_counts.values()) == task_count),
        _check("all_records_have_split_and_fold", len(records) == task_count and all("split" in row and "fold" in row for row in records)),
        _check("splitter_uses_task_ids_only", guardrails.get("uses_task_ids_only") is True),
        _check("splitter_does_not_read_eval_or_answer", guardrails.get("reads_eval_or_answer_files") is False),
        _check("official_scores_not_available_to_splitter", guardrails.get("official_scores_available_to_splitter") is False),
    ]
    fail_count = sum(int(not check["passed"]) for check in checks)
    return {
        "dataset_name": manifest.get("dataset_name"),
        "task_count": task_count,
        "split_counts": split_counts,
        "fold_count": fold_count,
        "fold_counts": fold_counts,
        "status": "pass" if fail_count == 0 else "fail",
        "checks": checks,
    }


def _check(name: str, passed: bool) -> dict[str, Any]:
    return {"name": name, "passed": bool(passed), "status": "pass" if passed else "fail"}


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Audit deterministic split/holdout/CV design manifests.")
    parser.add_argument("split_manifests", nargs="+")
    parser.add_argument("--output")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    report = build_split_design_audit(args.split_manifests)
    if args.output:
        output = Path(args.output)
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open("w", encoding="utf-8") as handle:
            write_split_design_audit(report, handle)
    else:
        write_split_design_audit(report, handle=__import__("sys").stdout)
    return 0 if report["status"] == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
