from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, TextIO


DEFAULT_SELECTION_SPLITS = ("train", "inner_validation")
DEFAULT_HOLDOUT_SPLIT = "outer_holdout"


def build_workflow_search_report(
    *,
    final_report_paths: list[str | Path],
    selection_splits: tuple[str, ...] = DEFAULT_SELECTION_SPLITS,
    holdout_split: str = DEFAULT_HOLDOUT_SPLIT,
) -> dict[str, Any]:
    if holdout_split in set(selection_splits):
        raise ValueError("holdout split must not be part of workflow selection splits")
    final_reports = [_load_json_record(path) for path in final_report_paths]
    rows = [
        row
        for record in final_reports
        for row in (record.get("json", {}) or {}).get("rows", []) or []
        if isinstance(row, dict) and _as_int(row.get("task_count"), 0) > 0
    ]
    candidates = _candidate_rows(rows, selection_splits)
    selections = _select_best_by_group(candidates)
    holdout_evaluation = _holdout_evaluation(rows, selections, holdout_split)
    status = "no_results" if not rows else "ready" if selections else "incomplete"
    return {
        "schema_version": "p5.workflow_search.v1",
        "status": status,
        "selection_policy": {
            "metric": "trusted_accuracy",
            "selection_splits": list(selection_splits),
            "holdout_split": holdout_split,
            "holdout_used_for_selection": False,
            "tie_breakers": ["trusted_correct_count", "agent_only_accuracy", "avg_sdk_cost_usd"],
        },
        "summary": {
            "final_report_count": len(final_reports),
            "row_count": len(rows),
            "candidate_count": len(candidates),
            "selection_count": len(selections),
            "holdout_evaluation_count": len(holdout_evaluation),
            "load_error_count": sum(int(bool(record.get("load_error"))) for record in final_reports),
        },
        "selections": selections,
        "holdout_evaluation": holdout_evaluation,
        "guardrails": {
            "offline_report_only": True,
            "model_calls_performed": False,
            "uses_hidden_or_evaluator_feedback": False,
            "holdout_used_for_selection": False,
        },
        "inputs": _compact_records(final_reports),
    }


def write_workflow_search_report(report: dict[str, Any], output_format: str, handle: TextIO) -> None:
    if output_format == "json":
        handle.write(json.dumps(report, indent=2, ensure_ascii=False, default=str))
        handle.write("\n")
        return
    if output_format != "markdown":
        raise ValueError(f"unsupported format: {output_format}")
    handle.write(_format_markdown(report))


def _candidate_rows(rows: list[dict[str, Any]], selection_splits: tuple[str, ...]) -> list[dict[str, Any]]:
    allowed = set(selection_splits)
    return [row for row in rows if str(row.get("split") or "") in allowed]


def _select_best_by_group(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in rows:
        key = (str(row.get("dataset_name") or ""), str(row.get("model") or ""))
        grouped.setdefault(key, []).append(row)
    selections = []
    for (dataset, model), items in sorted(grouped.items()):
        best = sorted(items, key=_selection_sort_key)[0]
        selections.append(
            {
                "dataset_name": dataset,
                "model": model,
                "selected_workflow_preset": best.get("workflow_preset"),
                "selected_from_split": best.get("split"),
                "trusted_accuracy": _as_float(best.get("trusted_accuracy"), 0.0),
                "trusted_correct_count": _as_int(best.get("trusted_correct_count"), 0),
                "task_count": _as_int(best.get("task_count"), 0),
                "avg_sdk_cost_usd": _as_float(best.get("avg_sdk_cost_usd"), 0.0),
                "selection_row": _row_label(best),
            }
        )
    return selections


def _selection_sort_key(row: dict[str, Any]) -> tuple[float, int, float, str, str]:
    return (
        -_as_float(row.get("trusted_accuracy"), 0.0),
        -_as_int(row.get("trusted_correct_count"), 0),
        _as_float(row.get("avg_sdk_cost_usd"), 0.0),
        str(row.get("workflow_preset") or ""),
        str(row.get("split") or ""),
    )


def _holdout_evaluation(
    rows: list[dict[str, Any]],
    selections: list[dict[str, Any]],
    holdout_split: str,
) -> list[dict[str, Any]]:
    selected = {
        (item["dataset_name"], item["model"]): item["selected_workflow_preset"]
        for item in selections
    }
    evaluations = []
    for row in rows:
        key = (str(row.get("dataset_name") or ""), str(row.get("model") or ""))
        if str(row.get("split") or "") != holdout_split:
            continue
        if selected.get(key) != row.get("workflow_preset"):
            continue
        evaluations.append(
            {
                "dataset_name": row.get("dataset_name"),
                "model": row.get("model"),
                "workflow_preset": row.get("workflow_preset"),
                "holdout_split": holdout_split,
                "trusted_accuracy": _as_float(row.get("trusted_accuracy"), 0.0),
                "trusted_correct_count": _as_int(row.get("trusted_correct_count"), 0),
                "task_count": _as_int(row.get("task_count"), 0),
                "avg_sdk_cost_usd": _as_float(row.get("avg_sdk_cost_usd"), 0.0),
            }
        )
    return evaluations


def _row_label(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "dataset_name": row.get("dataset_name"),
        "model": row.get("model"),
        "split": row.get("split"),
        "fold": row.get("fold"),
        "workflow_preset": row.get("workflow_preset"),
        "task_count": row.get("task_count"),
    }


def _format_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# Workflow Search Report",
        "",
        f"Status: **{report.get('status')}**",
        "",
        "| Metric | Value |",
        "| --- | ---: |",
        f"| Candidate rows | {(report.get('summary', {}) or {}).get('candidate_count', 0)} |",
        f"| Selections | {(report.get('summary', {}) or {}).get('selection_count', 0)} |",
        f"| Holdout evaluations | {(report.get('summary', {}) or {}).get('holdout_evaluation_count', 0)} |",
        "",
    ]
    selections = report.get("selections", []) or []
    if selections:
        lines.extend(
            [
                "| Dataset | Model | Selected Preset | Selected Split | Trusted Acc | Avg Cost |",
                "| --- | --- | --- | --- | ---: | ---: |",
            ]
        )
        for item in selections:
            lines.append(
                "| {dataset} | {model} | {preset} | {split} | {acc:.2f}% | ${cost:.4f} |".format(
                    dataset=item.get("dataset_name", ""),
                    model=item.get("model", ""),
                    preset=item.get("selected_workflow_preset", ""),
                    split=item.get("selected_from_split", ""),
                    acc=_as_float(item.get("trusted_accuracy"), 0.0) * 100,
                    cost=_as_float(item.get("avg_sdk_cost_usd"), 0.0),
                )
            )
        lines.append("")
    else:
        lines.extend(["No workflow selections are available yet.", ""])
    return "\n".join(lines).rstrip() + "\n"


def _load_json_record(path: str | Path) -> dict[str, Any]:
    item = Path(path)
    record = {"path": str(item), "exists": item.exists()}
    try:
        record["json"] = json.loads(item.read_text(encoding="utf-8"))
    except Exception as exc:
        record["load_error"] = repr(exc)
        record["json"] = {}
    return record


def _compact_records(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "path": record.get("path"),
            "exists": record.get("exists"),
            "load_error": record.get("load_error"),
            "schema_version": (record.get("json", {}) or {}).get("schema_version"),
        }
        for record in records
    ]


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Offline workflow search without holdout leakage.")
    parser.add_argument("--final-report", nargs="+", required=True)
    parser.add_argument("--selection-split", action="append", default=list(DEFAULT_SELECTION_SPLITS))
    parser.add_argument("--holdout-split", default=DEFAULT_HOLDOUT_SPLIT)
    parser.add_argument("--format", choices=["json", "markdown"], default="json")
    parser.add_argument("--output")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    report = build_workflow_search_report(
        final_report_paths=args.final_report,
        selection_splits=tuple(args.selection_split),
        holdout_split=args.holdout_split,
    )
    if args.output:
        output = Path(args.output)
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open("w", encoding="utf-8") as handle:
            write_workflow_search_report(report, args.format, handle)
    else:
        write_workflow_search_report(report, args.format, __import__("sys").stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
