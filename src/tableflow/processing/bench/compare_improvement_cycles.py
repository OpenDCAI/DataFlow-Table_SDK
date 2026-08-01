from __future__ import annotations

import argparse
import json
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

SCHEMA_VERSION = "processing_sdk_cc.internal.improvement_cycle_comparison.v1"

INFRASTRUCTURE_STATUSES = {"provider_or_scheduler_error", "unresolved_provider", "unresolved_timeout"}
VALID_SUMMARY_ROWS_KEY = "rows"


@dataclass(frozen=True)
class RunSpec:
    label: str
    path: Path
    attempt_policy: str = "selected"


def _read_json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"expected JSON object in {path}")
    return value


def parse_run_spec(value: str) -> RunSpec:
    if "=" in value:
        label, raw_path = value.split("=", 1)
        return RunSpec(label=label.strip(), path=Path(raw_path.strip()))
    path = Path(value)
    return RunSpec(label=path.name if path.name else path.stem, path=path)


def _row_for_attempt_policy(row: dict[str, Any], attempt_policy: str) -> dict[str, Any]:
    if attempt_policy == "selected":
        return row
    if attempt_policy != "first":
        raise ValueError(f"unsupported attempt policy: {attempt_policy}")
    history = row.get("retry_history")
    if not isinstance(history, list) or not history or not isinstance(history[0], dict):
        return row
    first = history[0]
    normalized = dict(row)
    for key in ("offline_success", "offline_score", "scored_task", "evaluation_status", "runtime_success"):
        if key in first:
            normalized[key] = first[key]
    normalized["selected_attempt"] = int(first.get("attempt") or 1)
    return normalized


def _is_infrastructure(row: dict[str, Any]) -> bool:
    status = str(row.get("evaluation_status") or "").strip().casefold()
    return status in INFRASTRUCTURE_STATUSES or status.startswith("unresolved_")


def _is_gold_exact_scorer(row: dict[str, Any]) -> bool:
    report = row.get("benchmark_report")
    if not isinstance(report, dict):
        return True
    if report.get("scored") is False:
        return False
    scope = str(report.get("metric_scope") or "").casefold()
    if "validity only" in scope or "well-formed only" in scope or scope.strip() == "none":
        return False
    source = str(report.get("source") or "").casefold()
    if source == "external_unscored":
        return False
    return True


def offline_exact_status(row: dict[str, Any]) -> str:
    if _is_infrastructure(row):
        return "infrastructure_unresolved"
    if row.get("scored_task") is False:
        return "unscored"
    if not _is_gold_exact_scorer(row):
        return "unscored"
    offline_success = row.get("offline_success")
    if isinstance(offline_success, bool):
        return "correct" if offline_success else "wrong"
    report = row.get("benchmark_report")
    report_success = report.get("success") if isinstance(report, dict) else False
    return "correct" if bool(report_success) else "wrong"


def runtime_accept_status(row: dict[str, Any]) -> str:
    for key in ("runtime_accepted", "runtime_success"):
        value = row.get(key)
        if isinstance(value, bool):
            return "accepted" if value else "rejected"

    output_selection = row.get("output_selection")
    if isinstance(output_selection, dict) and isinstance(output_selection.get("runtime_accepted"), bool):
        return "accepted" if output_selection["runtime_accepted"] else "rejected"
    runtime_result = row.get("runtime_result")
    if isinstance(runtime_result, dict) and isinstance(runtime_result.get("success"), bool):
        return "accepted" if runtime_result["success"] else "rejected"
    return "unknown"


def _summary_files(path: Path) -> list[Path]:
    if path.is_file() and path.name == "summary.json":
        return [path]
    direct = path / "summary.json"
    if direct.is_file():
        return [direct]

    candidates: list[Path] = []
    for candidate in sorted(path.rglob("summary.json")):
        if not candidate.exists():
            continue
        payload = _read_json(candidate)
        rows = payload.get(VALID_SUMMARY_ROWS_KEY)
        if not isinstance(rows, list):
            continue
        has_dataset_field = bool(str(payload.get("dataset") or "").strip())
        has_row_dataset = any(isinstance(row, dict) and str(row.get("dataset") or "").strip() for row in rows)
        if has_dataset_field or has_row_dataset:
            candidates.append(candidate)
    return candidates


def _infer_dataset_from_row_path(row_path: Path) -> str:
    # Expected: <root>/<dataset>/<task_id>/benchmark_smoke_row.json
    dataset = row_path.parent.parent.name if row_path.parent.parent != row_path.parent else ""
    return dataset


def _rows_from_path(path: Path) -> tuple[list[dict[str, Any]], list[str]]:
    if not path.exists():
        raise FileNotFoundError(path)

    rows: list[dict[str, Any]] = []
    sources: list[str] = []

    summary_files = _summary_files(path)
    if summary_files:
        for summary_path in summary_files:
            payload = _read_json(summary_path)
            dataset = str(payload.get("dataset") or "").strip()
            payload_rows = payload.get(VALID_SUMMARY_ROWS_KEY)
            if not isinstance(payload_rows, list):
                continue
            for raw_row in payload_rows:
                if not isinstance(raw_row, dict):
                    continue
                row = dict(raw_row)
                if dataset and not row.get("dataset"):
                    row["dataset"] = dataset
                if not row.get("dataset") and not dataset:
                    row["dataset"] = _infer_dataset_from_row_path(summary_path)
                rows.append(row)
                sources.append(str(summary_path))
        return rows, sources

    search_root = path if path.is_dir() else path.parent
    if search_root.is_file():
        row_files = [search_root]
    else:
        row_files = sorted(search_root.rglob("benchmark_smoke_row.json"))

    for row_path in row_files:
        row = _read_json(row_path)
        if "dataset" not in row and not row.get("dataset"):
            inferred = _infer_dataset_from_row_path(row_path)
            if inferred:
                row["dataset"] = inferred
        rows.append(row)
        sources.append(str(row_path))

    return rows, sources


def load_run(spec: RunSpec) -> dict[str, Any]:
    rows, sources = _rows_from_path(spec.path)
    tasks: dict[str, dict[str, dict[str, Any]]] = {}
    for raw_row in rows:
        row = _row_for_attempt_policy(raw_row, spec.attempt_policy)
        dataset = str(row.get("dataset") or "").strip()
        task_id = str(row.get("task_id") or "").strip()
        if not dataset or not task_id:
            continue
        dataset_tasks = tasks.setdefault(dataset, {})
        if task_id in dataset_tasks:
            raise ValueError(
                f"duplicate task {dataset}/{task_id} in run {spec.label}; "
                "pass a narrower run root"
            )
        dataset_tasks[task_id] = {
            "offline_exact_status": offline_exact_status(row),
            "runtime_accept_status": runtime_accept_status(row),
        }

    offline_counter: Counter[str] = Counter()
    runtime_counter: Counter[str] = Counter()
    dataset_summaries: dict[str, Any] = {}
    task_count = 0
    for dataset in sorted(tasks):
        task_count += len(tasks[dataset])
        dataset_offline = Counter(item["offline_exact_status"] for item in tasks[dataset].values())
        dataset_runtime = Counter(item["runtime_accept_status"] for item in tasks[dataset].values())
        offline_counter.update(dataset_offline)
        runtime_counter.update(dataset_runtime)
        dataset_summaries[dataset] = {
            "task_count": len(tasks[dataset]),
            "offline_gold_exact": _status_counts_payload(dataset_offline),
            "runtime_accept": _runtime_counts_payload(dataset_runtime),
        }

    return {
        "label": spec.label,
        "path": str(spec.path),
        "attempt_policy": spec.attempt_policy,
        "sources": sources,
        "task_count": task_count,
        "tasks": tasks,
        "datasets": dataset_summaries,
        "offline_gold_exact": _status_counts_payload(offline_counter),
        "runtime_accept": _runtime_counts_payload(runtime_counter),
    }


def _status_counts_payload(counts: Counter[str]) -> dict[str, int]:
    return {
        "correct": counts["correct"],
        "wrong": counts["wrong"],
        "infrastructure_unresolved": counts["infrastructure_unresolved"],
        "unscored": counts["unscored"],
    }


def _runtime_counts_payload(counts: Counter[str]) -> dict[str, int]:
    return {
        "accepted": counts["accepted"],
        "rejected": counts["rejected"],
        "unknown": counts["unknown"],
    }


def _task_ref(dataset: str, task_id: str, **extra: Any) -> dict[str, Any]:
    item = {"dataset": dataset, "task_id": task_id}
    item.update(extra)
    return item


def _compare_dataset(
    before_tasks: dict[str, dict[str, Any]],
    after_tasks: dict[str, dict[str, Any]],
    *,
    dataset: str,
) -> dict[str, Any]:
    transitions = Counter({"C->C": 0, "W->C": 0, "C->W": 0, "W->W": 0})
    runtime_transitions: Counter[str] = Counter()
    improvements: list[dict[str, Any]] = []
    regressions: list[dict[str, Any]] = []
    infrastructure: list[dict[str, Any]] = []
    unscored: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []

    all_task_ids = sorted(set(before_tasks) | set(after_tasks))
    for task_id in all_task_ids:
        before = before_tasks.get(task_id)
        after = after_tasks.get(task_id)
        if before is None or after is None:
            missing.append(
                _task_ref(
                    dataset,
                    task_id,
                    before_status=before["offline_exact_status"] if before else "missing",
                    after_status=after["offline_exact_status"] if after else "missing",
                )
            )
            continue

        before_runtime = before["runtime_accept_status"]
        after_runtime = after["runtime_accept_status"]
        runtime_transitions[f"{before_runtime}->{after_runtime}"] += 1

        before_status = before["offline_exact_status"]
        after_status = after["offline_exact_status"]
        task = _task_ref(
            dataset,
            task_id,
            before_status=before_status,
            after_status=after_status,
            before_runtime_accept=before_runtime,
            after_runtime_accept=after_runtime,
        )

        if before_status == "infrastructure_unresolved" or after_status == "infrastructure_unresolved":
            infrastructure.append(task)
            continue
        if before_status == "unscored" or after_status == "unscored":
            unscored.append(task)
            continue

        transition = f"{before_status[0].upper()}->{after_status[0].upper()}"
        transitions[transition] += 1
        if transition == "W->C":
            improvements.append(task)
        elif transition == "C->W":
            regressions.append(task)

    return {
        "task_union_count": len(all_task_ids),
        "comparable_gold_exact_count": sum(transitions.values()),
        "transitions": dict(transitions),
        "net_change": transitions["W->C"] - transitions["C->W"],
        "improvement_tasks": improvements,
        "regression_tasks": regressions,
        "infrastructure_unresolved_count": len(infrastructure),
        "infrastructure_unresolved_tasks": infrastructure,
        "unscored_count": len(unscored),
        "unscored_tasks": unscored,
        "missing_count": len(missing),
        "missing_tasks": missing,
        "runtime_accept_transitions": dict(sorted(runtime_transitions.items())),
    }


def compare_runs(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    before_all = before["tasks"]
    after_all = after["tasks"]
    datasets: dict[str, Any] = {}
    for dataset in sorted(set(before_all) | set(after_all)):
        datasets[dataset] = _compare_dataset(
            before_all.get(dataset, {}),
            after_all.get(dataset, {}),
            dataset=dataset,
        )

    combined_before: dict[str, dict[str, Any]] = {}
    combined_after: dict[str, dict[str, Any]] = {}
    for dataset, tasks in before_all.items():
        combined_before.update({f"{dataset}/{task_id}": task for task_id, task in tasks.items()})
    for dataset, tasks in after_all.items():
        combined_after.update({f"{dataset}/{task_id}": task for task_id, task in tasks.items()})

    overall = _compare_dataset(combined_before, combined_after, dataset="all")
    for field in (
        "improvement_tasks",
        "regression_tasks",
        "infrastructure_unresolved_tasks",
        "unscored_tasks",
        "missing_tasks",
    ):
        normalized: list[dict[str, Any]] = []
        for item in overall[field]:
            dataset = str(item["dataset"])
            task_id = str(item["task_id"])
            if dataset == "all" and "/" in task_id:
                split_dataset, split_task = task_id.split("/", 1)
                dataset = split_dataset
                task_id = split_task
            normalized.append(
                {
                    "dataset": dataset,
                    "task_id": task_id,
                }
            )
            if "before_status" in item:
                normalized[-1]["before_status"] = item["before_status"]
            if "after_status" in item:
                normalized[-1]["after_status"] = item["after_status"]
            if "before_runtime_accept" in item:
                normalized[-1]["before_runtime_accept"] = item["before_runtime_accept"]
            if "after_runtime_accept" in item:
                normalized[-1]["after_runtime_accept"] = item["after_runtime_accept"]
        overall[field] = normalized

    return {
        "from": before["label"],
        "to": after["label"],
        "overall": overall,
        "datasets": datasets,
    }


def build_comparison(run_specs: Iterable[RunSpec]) -> dict[str, Any]:
    specs = list(run_specs)
    if len(specs) < 2:
        raise ValueError("at least two benchmark roots are required")
    labels = [spec.label for spec in specs]
    if len(labels) != len(set(labels)):
        raise ValueError("run labels must be unique")

    runs = [load_run(spec) for spec in specs]
    adjacent_comparisons = [compare_runs(runs[i - 1], runs[i]) for i in range(1, len(runs))]
    baseline_to_latest = compare_runs(runs[0], runs[-1])

    return {
        "schema_version": SCHEMA_VERSION,
        "policy": {
            "offline_gold_exact": "correct/wrong/infrastructure_unresolved/unscored from scorer artifacts only",
            "runtime_acceptance": "captured independently; not used in C/W transitions",
            "input_scope": "benchmark summary.json and benchmark_smoke_row.json artifacts only",
        },
        "runs": [{key: value for key, value in run.items() if key != "tasks"} for run in runs],
        "adjacent_comparisons": adjacent_comparisons,
        "baseline_to_latest": baseline_to_latest,
    }


def _escape_markdown(value: Any) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ")


def _render_task_list(items: list[dict[str, Any]]) -> list[str]:
    if not items:
        return ["- None"]
    return [f"- `{item['dataset']}/{item['task_id']}`" for item in items]


def _render_comparison_block(comparison: dict[str, Any], *, heading_level: int = 2) -> list[str]:
    prefix = "#" * heading_level
    lines = [f"{prefix} {comparison['from']} -> {comparison['to']}", ""]
    lines.extend(
        [
            "| Dataset | C->C | W->C | C->W | W->W | Net | Infra unresolved | Unscored | Missing |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )
    rows = [("Overall", comparison["overall"]), *comparison["datasets"].items()]
    for name, payload in rows:
        transitions = payload["transitions"]
        lines.append(
            f"| {_escape_markdown(name)} | {transitions['C->C']} | {transitions['W->C']} | "
            f"{transitions['C->W']} | {transitions['W->W']} | {payload['net_change']:+d} | "
            f"{payload['infrastructure_unresolved_count']} | {payload['unscored_count']} | {payload['missing_count']} |"
        )

    lines.extend(
        [
            "",
            "Net change:",
            f"- overall: `{comparison['overall']['net_change']}` (W->C - C->W)",
            "",
            f"Regression tasks ({len(comparison['overall']['regression_tasks'])}):",
            *_render_task_list(comparison["overall"]["regression_tasks"]),
            "",
            f"Improvement tasks ({len(comparison['overall']['improvement_tasks'])}):",
            *_render_task_list(comparison["overall"]["improvement_tasks"]),
            "",
            "Runtime acceptance transitions (independent of Gold exact):",
            *_render_task_list_from_transitions(comparison["overall"]["runtime_accept_transitions"]),
            "",
        ]
    )
    return lines


def _render_task_list_from_transitions(items: dict[str, int]) -> list[str]:
    if not items:
        return ["- None"]
    return [f"- `{status}`: {count}" for status, count in sorted(items.items())]


def render_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# Improvement Cycle Comparison",
        "",
        "Gold-exact correctness uses offline scorer rows only.",
        "Runtime acceptance is rendered separately and never feeds C/W transitions.",
        "",
        "## Runs",
        "",
        "| Run | Tasks | Correct | Wrong | Infra unresolved | Unscored | Runtime accepted | Runtime rejected | Runtime unknown |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for run in report["runs"]:
        exact = run["offline_gold_exact"]
        runtime = run["runtime_accept"]
        lines.append(
            f"| {_escape_markdown(run['label'])} | {run['task_count']} | {exact['correct']} | "
            f"{exact['wrong']} | {exact['infrastructure_unresolved']} | {exact['unscored']} | "
            f"{runtime['accepted']} | {runtime['rejected']} | {runtime['unknown']} |"
        )
    lines.extend(["", "## Adjacent Comparisons", ""])
    for comparison in report["adjacent_comparisons"]:
        lines.extend(_render_comparison_block(comparison, heading_level=3))

    if len(report["runs"]) > 2:
        lines.extend(["## Baseline to Latest", ""])
        lines.extend(_render_comparison_block(report["baseline_to_latest"], heading_level=3))

    return "\n".join(lines).rstrip() + "\n"


def write_comparison(
    report: dict[str, Any],
    *,
    output_dir: Path,
    json_name: str = "improvement_cycle_comparison.json",
    markdown_name: str = "improvement_cycle_comparison.md",
) -> tuple[Path, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / json_name
    markdown_path = output_dir / markdown_name
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    markdown_path.write_text(render_markdown(report), encoding="utf-8")
    return json_path, markdown_path


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Compare two or more benchmark runs by offline Gold-exact scorer status."
    )
    parser.add_argument(
        "runs",
        nargs="+",
        help="Run roots or summary.json paths. Optionally prefix each with LABEL=PATH.",
    )
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--json-name", default="improvement_cycle_comparison.json")
    parser.add_argument("--markdown-name", default="improvement_cycle_comparison.md")
    parser.add_argument(
        "--attempt-policy",
        choices=["selected", "first"],
        default="selected",
        help="Use the final selected task result or the first scheduler attempt from retry_history.",
    )
    args = parser.parse_args()

    specs = [
        RunSpec(label=spec.label, path=spec.path, attempt_policy=args.attempt_policy)
        for spec in (parse_run_spec(value) for value in args.runs)
    ]
    report = build_comparison(specs)
    json_path, markdown_path = write_comparison(
        report,
        output_dir=args.output_dir,
        json_name=args.json_name,
        markdown_name=args.markdown_name,
    )
    print(json.dumps({"json": str(json_path), "markdown": str(markdown_path)}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
