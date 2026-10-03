from __future__ import annotations

import contextlib
import hashlib
import importlib
import importlib.util
import io
import json
import os
import shutil
import sys
import time
import tempfile
import uuid
from collections import defaultdict
from contextlib import AbstractContextManager
from pathlib import Path
from statistics import mean, median
from typing import Any, Callable, Iterable

import yaml

from .sheetcopilot_dataset import (
    SheetCopilotCase,
    load_sheetcopilot_cases,
    resolve_sheetcopilot_dataset_root,
    select_sheetcopilot_cases,
    sha256_file,
    sheetcopilot_public_digest,
)
from .sheetcopilot_runner import (
    SheetCopilotRunError,
    read_sheetcopilot_records,
    sheetcopilot_condition_root,
)


SCORE_SCHEMA = "tableflow.processing.sheetcopilot-score.v1"
REPORT_SCHEMA = "tableflow.processing.sheetcopilot-report.v1"
GT_VERSIONS = {"v1": "task_sheet_answers", "v2": "task_sheet_answers_v2"}
Comparator = Callable[[Path, Path, dict[str, Any]], Any]


class SheetCopilotCoverageError(SheetCopilotRunError):
    pass


def score_sheetcopilot_condition(
    *,
    data_root: str | Path,
    run_root: str | Path,
    backend: str,
    model: str,
    gt_version: str = "v1",
    official_repo: str | Path | None = None,
    comparator: Comparator | None = None,
    force_rescore: bool = False,
    input_rate_per_million: float | None = None,
    output_rate_per_million: float | None = None,
    cache_read_rate_per_million: float | None = None,
    cache_write_rate_per_million: float | None = None,
    through_repeat: int | None = None,
    allow_partial: bool = False,
) -> dict[str, Any]:
    if gt_version not in GT_VERSIONS:
        raise ValueError(f"Unsupported ground-truth version: {gt_version}")
    dataset_root = resolve_sheetcopilot_dataset_root(data_root)
    condition_root = sheetcopilot_condition_root(run_root, backend, model)
    manifest = _read_json(condition_root / "manifest.json")
    if not manifest:
        raise FileNotFoundError(f"Run manifest not found: {condition_root}")
    if manifest.get("backend") != backend or manifest.get("model") != model:
        raise SheetCopilotCoverageError("Requested condition does not match its manifest")

    all_cases = load_sheetcopilot_cases(dataset_root)
    cases = select_sheetcopilot_cases(
        all_cases,
        scope=str(manifest.get("scope") or "processing"),
        task_uids=manifest.get("task_uids") or [],
    )
    if sheetcopilot_public_digest(cases) != manifest.get("dataset_public_digest"):
        raise SheetCopilotCoverageError("Dataset changed since generation")
    planned_repeats = int(manifest.get("repeats") or 0)
    if planned_repeats < 1:
        raise SheetCopilotCoverageError("Manifest repeat count is invalid")
    repeats = through_repeat or planned_repeats
    if not 1 <= repeats <= planned_repeats:
        raise SheetCopilotCoverageError(
            f"through_repeat must be between 1 and {planned_repeats}"
        )
    records = read_sheetcopilot_records(condition_root)
    terminal = _strict_terminal_coverage(cases, repeats, records, allow_missing=allow_partial)
    planned_task_count = len(cases)
    if allow_partial:
        if repeats != 1:
            raise ValueError("Partial task scoring currently requires one repeat")
        cases = [case for case in cases if (case.uid, 1) in terminal]
        if not cases:
            return {"interim": True, "scored_task_count": 0, "planned_task_count": planned_task_count}

    repo_root = (
        Path(official_repo).expanduser().resolve()
        if official_repo is not None
        else dataset_root.parent
    )
    gt_root = dataset_root / GT_VERSIONS[gt_version]
    if not gt_root.is_dir():
        raise FileNotFoundError(f"Ground-truth directory not found: {gt_root}")
    references_by_task = {
        case.uid: _ground_truth_references(gt_root, case) for case in cases
    }

    score_root = condition_root / "scores" / f"gt-{gt_version}"
    score_rows: list[dict[str, Any]] = []
    completed = [record for record in terminal.values() if record["status"] == "completed"]
    with _comparator_context(repo_root, comparator, required=bool(completed)) as compare:
        comparator_info = compare.info
        completed_uids = {str(record["task_uid"]) for record in completed}
        if (
            comparator_info["backend"] == "official_ubuntu_hybrid"
            and any(
                _references_need_uno(references_by_task[uid])
                for uid in completed_uids
            )
            and not (shutil.which("soffice") or shutil.which("libreoffice"))
        ):
            raise SheetCopilotRunError(
                "Official Excel COM is unavailable and at least one completed task "
                "requires chart/pivot comparison, but LibreOffice 'soffice' is not "
                "installed. Run scoring from an interactive Excel session or install "
                "the official Ubuntu evaluator dependencies."
            )
        for case in cases:
            references = references_by_task[case.uid]
            gt_digest = _reference_digest(references)
            for repeat in range(1, repeats + 1):
                record = terminal[(case.uid, repeat)]
                checkpoint = score_root / case.uid / f"repeat_{repeat:02d}.json"
                identity = _score_identity(
                    record,
                    gt_version=gt_version,
                    gt_digest=gt_digest,
                    comparator_digest=comparator_info["digest"],
                )
                cached = _read_json(checkpoint)
                if cached:
                    if cached.get("identity") != identity:
                        if not force_rescore:
                            raise SheetCopilotCoverageError(
                                "Score checkpoint identity changed: "
                                f"{checkpoint}; use force_rescore"
                            )
                    else:
                        score_rows.append(cached)
                        continue
                scoring_started = time.monotonic()
                row = _score_one(
                    case,
                    repeat=repeat,
                    record=record,
                    condition_root=condition_root,
                    references=references,
                    compare=compare,
                    identity=identity,
                )
                row["scoring_seconds"] = round(time.monotonic() - scoring_started, 6)
                _write_json(checkpoint, row)
                score_rows.append(row)

    report = _build_report(
        manifest=manifest,
        rows=score_rows,
        records=records,
        comparator_info=comparator_info,
        gt_version=gt_version,
        pricing={
            "input_rate_per_million": input_rate_per_million,
            "output_rate_per_million": output_rate_per_million,
            "cache_read_rate_per_million": cache_read_rate_per_million,
            "cache_write_rate_per_million": cache_write_rate_per_million,
        },
        scored_repeats=repeats,
    )
    partial_tasks = len(cases) < planned_task_count
    report["interim"] = bool(report["interim"] or partial_tasks)
    report["scored_task_count"] = len(cases)
    report["planned_task_count"] = planned_task_count
    stem = "partial-report" if partial_tasks else ("report" if repeats == planned_repeats else f"interim-through-repeat-{repeats:02d}")
    _write_json(score_root / f"{stem}.json", report)
    (score_root / f"{stem}.md").write_text(
        render_sheetcopilot_report(report),
        encoding="utf-8",
    )
    return report


def build_sheetcopilot_comparison(
    *,
    run_root: str | Path,
    backends: Iterable[str],
    models: Iterable[str],
    gt_version: str = "v1",
) -> dict[str, Any]:
    root = Path(run_root).expanduser().resolve()
    rows: list[dict[str, Any]] = []
    comparison_identity: dict[str, Any] | None = None
    for backend in backends:
        for model in models:
            condition = sheetcopilot_condition_root(root, backend, model)
            manifest = _read_json(condition / "manifest.json")
            if not manifest:
                raise FileNotFoundError(f"Condition manifest not found: {condition}")
            identity = {
                key: manifest.get(key)
                for key in (
                    "scope",
                    "repeats",
                    "task_uids",
                    "dataset_public_digest",
                    "prompt_contract",
                    "prompt_set_digest",
                    "module_objective_set_digest",
                    "model_call_limit",
                    "context_window",
                    "timeout_sec",
                    "processing_source_digest",
                )
            }
            if comparison_identity is None:
                comparison_identity = identity
            elif identity != comparison_identity:
                changed = sorted(
                    key for key in identity if identity.get(key) != comparison_identity.get(key)
                )
                raise SheetCopilotCoverageError(
                    "Cannot compare incompatible generation conditions; changed fields: "
                    + ", ".join(changed)
                )
            path = condition / "scores" / f"gt-{gt_version}" / "report.json"
            report = _read_json(path)
            if not report:
                raise FileNotFoundError(f"Condition score report not found: {path}")
            if report.get("schema_version") != REPORT_SCHEMA:
                raise SheetCopilotRunError(f"Unsupported score report: {path}")
            exec_score = report["aggregate"]["Exec@1"]
            pass_score = report["aggregate"]["Pass@1"]
            cost = report["cost"]
            rows.append(
                {
                    "backend": backend,
                    "model": model,
                    "sdk_variant": manifest.get("sdk_variant"),
                    "processing_source_digest": manifest.get("processing_source_digest"),
                    "task_count": report["task_count"],
                    "repeats": report["repeats"],
                    "Exec@1": exec_score,
                    "Pass@1": pass_score,
                    "mean_valid_repeat_latency_sec": report["efficiency"][
                        "valid_repeat_latency_sec"
                    ]["mean"],
                    "model_call_count": report["efficiency"]["model_call_count"],
                    "tokens": report["efficiency"]["tokens_including_excluded_failures"],
                    "reported_cost_usd": cost["reported_cost_usd"],
                    "estimated_cost_usd": cost["estimated_cost_usd"],
                }
            )
    comparison = {
        "schema_version": "tableflow.processing.sheetcopilot-comparison.v1",
        "run_root": str(root),
        "ground_truth_version": gt_version,
        "generation_identity": comparison_identity or {},
        "rows": rows,
    }
    _write_json(root / f"SHEETCOPILOT_COMPARISON_gt-{gt_version}.json", comparison)
    (root / f"SHEETCOPILOT_COMPARISON_gt-{gt_version}.md").write_text(
        render_sheetcopilot_comparison(comparison),
        encoding="utf-8",
    )
    return comparison


def _score_one(
    case: SheetCopilotCase,
    *,
    repeat: int,
    record: dict[str, Any],
    condition_root: Path,
    references: list[tuple[Path, Path, dict[str, Any]]],
    compare: "_ComparatorHandle",
    identity: dict[str, Any],
) -> dict[str, Any]:
    base = {
        "schema_version": SCORE_SCHEMA,
        "identity": identity,
        "task_uid": case.uid,
        "repeat": repeat,
        "categories": list(case.categories),
        "status": record["status"],
        "exec": 0,
        "pass": 0,
        "matched_gt": None,
        "comparisons": [],
        "score_status": "completed",
    }
    if record["status"] == "agent_failure":
        return base
    output = condition_root / str(record.get("published_output_path") or "")
    expected_sha = str(record.get("artifact_sha256") or "")
    if not output.is_file() or sha256_file(output) != expected_sha:
        raise SheetCopilotCoverageError(f"Completed output is missing or changed: {output}")
    base["exec"] = 1
    for gt_path, check_path, check_board in references:
        try:
            report, passed, diagnostic = compare(gt_path, output, check_board)
        except AttributeError as exc:
            # The official Windows comparator assumes every conditional-format
            # rule exposes Excel's Formula1 property.  Valid built-in rules such
            # as AboveAverage do not, so a candidate can trigger AttributeError.
            # Treat that reference as a failed comparison instead of aborting
            # scoring for every later task in the condition.
            base["comparisons"].append(
                {
                    "gt": gt_path.name,
                    "check_board": check_path.name,
                    "passed": False,
                    "report": {},
                    "diagnostic": {
                        "kind": "official_comparator_candidate_shape_error",
                        "error": f"{type(exc).__name__}: {exc}",
                    },
                }
            )
            base["score_status"] = "scoring_pending"
            continue
        except Exception as exc:
            error_path = output.parent / f"{output.stem}_score_error.json"
            _write_json(
                error_path,
                {
                    "task_uid": case.uid,
                    "repeat": repeat,
                    "gt": gt_path.name,
                    "error": f"{type(exc).__name__}: {exc}",
                },
            )
            raise SheetCopilotRunError(
                f"Official comparator failed for {case.uid} repeat {repeat}: {exc}"
            ) from exc
        comparison = {
            "gt": gt_path.name,
            "check_board": check_path.name,
            "passed": passed,
            "report": report,
        }
        object_checks = getattr(compare, 'object_checks', None)
        if object_checks:
            comparison['individual_object_checks'] = list(object_checks)
            comparison['object_checks_truncated'] = compare.object_checks_truncated
        if diagnostic:
            comparison["diagnostic"] = diagnostic
        base["comparisons"].append(comparison)
        if passed:
            base["pass"] = 1
            base["score_status"] = "completed"
            base["matched_gt"] = gt_path.name
            break
    if base["score_status"] == "scoring_pending" and not base["pass"]:
        # An official comparator exception is neither evidence of failure nor
        # a zero.  Preserve the delivered artifact and make the report
        # explicitly incomplete until the same artifact can be rescored.
        base["pass"] = None
    return base


def _strict_terminal_coverage(
    cases: list[SheetCopilotCase],
    repeats: int,
    records: list[dict[str, Any]],
    *,
    allow_missing: bool = False,
) -> dict[tuple[str, int], dict[str, Any]]:
    expected = {(case.uid, repeat) for case in cases for repeat in range(1, repeats + 1)}
    terminal: dict[tuple[str, int], dict[str, Any]] = {}
    for record in records:
        key = (str(record.get("task_uid") or ""), int(record.get("repeat") or 0))
        if key not in expected or not record.get("valid_repeat"):
            continue
        if record.get("status") not in {"completed", "agent_failure"}:
            raise SheetCopilotCoverageError(f"Invalid terminal status for {key}")
        if key in terminal:
            raise SheetCopilotCoverageError(f"Duplicate terminal record for {key}")
        terminal[key] = record
    missing = sorted(expected - set(terminal))
    if missing and not allow_missing:
        sample = ", ".join(f"{uid}#r{repeat}" for uid, repeat in missing[:8])
        raise SheetCopilotCoverageError(
            f"Scoring requires complete {repeats}-repeat coverage; missing {len(missing)}: {sample}"
        )
    return terminal


def _ground_truth_references(
    gt_root: Path,
    case: SheetCopilotCase,
) -> list[tuple[Path, Path, dict[str, Any]]]:
    folder = gt_root / case.sheet_name / case.gt_task_name
    if not folder.is_dir():
        raise SheetCopilotCoverageError(f"Ground-truth task folder not found: {folder}")
    references: list[tuple[Path, Path, dict[str, Any]]] = []
    for gt_path in sorted(folder.glob("*.xlsx")):
        if gt_path.name.startswith("~$"):
            continue
        check_path = gt_path.with_name(gt_path.stem + "_check.yaml")
        try:
            value = yaml.safe_load(check_path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as exc:
            raise SheetCopilotCoverageError(f"Cannot load check-board {check_path}: {exc}") from exc
        check_board = value.get("check_board") if isinstance(value, dict) else None
        if not isinstance(check_board, dict):
            raise SheetCopilotCoverageError(f"Invalid check-board: {check_path}")
        references.append((gt_path, check_path, check_board))
    if not references:
        raise SheetCopilotCoverageError(f"No ground-truth references found: {folder}")
    return references


def _reference_digest(references: list[tuple[Path, Path, dict[str, Any]]]) -> str:
    digest = hashlib.sha256()
    for gt_path, check_path, _ in references:
        digest.update(gt_path.name.encode("utf-8"))
        digest.update(bytes.fromhex(sha256_file(gt_path)))
        digest.update(check_path.name.encode("utf-8"))
        digest.update(bytes.fromhex(sha256_file(check_path)))
    return digest.hexdigest()


def _references_need_uno(
    references: list[tuple[Path, Path, dict[str, Any]]],
) -> bool:
    return any(
        any(
            any((config.get(category) or {}).values())
            for config in check_board.values()
            if isinstance(config, dict)
            for category in ("charts", "pivot_tables")
        )
        for _gt_path, _check_path, check_board in references
    )


def _score_identity(
    record: dict[str, Any],
    *,
    gt_version: str,
    gt_digest: str,
    comparator_digest: str,
) -> dict[str, Any]:
    return {
        "attempt": [record.get("task_uid"), record.get("repeat"), record.get("infra_attempt")],
        "status": record.get("status"),
        "artifact_sha256": record.get("artifact_sha256"),
        "gt_version": gt_version,
        "gt_digest": gt_digest,
        "comparator_digest": comparator_digest,
    }


def _build_report(
    *,
    manifest: dict[str, Any],
    rows: list[dict[str, Any]],
    records: list[dict[str, Any]],
    comparator_info: dict[str, Any],
    gt_version: str,
    pricing: dict[str, float | None],
    scored_repeats: int,
) -> dict[str, Any]:
    repeats = scored_repeats
    per_repeat: list[dict[str, Any]] = []
    for repeat in range(1, repeats + 1):
        selected = [row for row in rows if row["repeat"] == repeat]
        scorable = [
            row for row in selected
            if row.get("score_status", "completed") == "completed"
        ]
        pending = [row for row in selected if row.get("score_status") == "scoring_pending"]
        total = len(selected)
        category_rows: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in selected:
            for category in row["categories"]:
                category_rows[category].append(row)
        per_repeat.append(
            {
                "repeat": repeat,
                "total": total,
                "scored_total": len(scorable),
                "scoring_pending_count": len(pending),
                "complete": not pending,
                "exec_count": sum(row["exec"] for row in scorable),
                "pass_count": sum(row["pass"] for row in scorable),
                "Exec@1": _rate(scorable, "exec"),
                "Pass@1": _rate(scorable, "pass"),
                "categories": {
                    category: {
                        "total": len(values),
                        "scored_total": len([
                            row for row in values
                            if row.get("score_status", "completed") == "completed"
                        ]),
                        "scoring_pending_count": len([
                            row for row in values
                            if row.get("score_status") == "scoring_pending"
                        ]),
                        "Exec@1": _rate([
                            row for row in values
                            if row.get("score_status", "completed") == "completed"
                        ], "exec"),
                        "Pass@1": _rate([
                            row for row in values
                            if row.get("score_status", "completed") == "completed"
                        ], "pass"),
                    }
                    for category, values in sorted(category_rows.items())
                },
            }
        )
    relevant_uids = set(manifest["task_uids"])
    relevant_records = [
        record
        for record in records
        if record.get("task_uid") in relevant_uids
        and int(record.get("repeat") or 0) <= repeats
    ]
    return {
        "schema_version": REPORT_SCHEMA,
        "run_id": manifest["run_id"],
        "backend": manifest["backend"],
        "model": manifest["model"],
        "scope": manifest["scope"],
        "task_count": manifest["task_count"],
        "repeats": repeats,
        "planned_repeats": int(manifest["repeats"]),
        "interim": (
            repeats < int(manifest["repeats"])
            or any(item["scoring_pending_count"] for item in per_repeat)
        ),
        "scoring_complete": not any(
            item["scoring_pending_count"] for item in per_repeat
        ),
        "scoring_pending_count": sum(
            item["scoring_pending_count"] for item in per_repeat
        ),
        "sdk_variant": manifest.get("sdk_variant", "unrecorded"),
        "ground_truth": {
            "version": gt_version,
            "paper_compatible": gt_version == "v1",
        },
        "comparator": comparator_info,
        "per_repeat": per_repeat,
        "aggregate": {
            "Exec@1": _distribution(item["Exec@1"] for item in per_repeat),
            "Pass@1": _distribution(item["Pass@1"] for item in per_repeat),
        },
        "efficiency": _efficiency(relevant_records),
        "cost": _cost(relevant_records, pricing),
        "action_metrics": {
            "A_mean": None,
            "A50": None,
            "A90": None,
            "comparable": False,
            "reason": (
                "Generic file-editing agents do not emit SheetCopilot atomic-action plans; "
                "CLI turn counts are not substituted for atomic actions."
            ),
        },
    }


def _efficiency(records: list[dict[str, Any]]) -> dict[str, Any]:
    valid = [record for record in records if record.get("valid_repeat")]
    durations = [float(record.get("duration_sec") or 0.0) for record in valid]
    usage = _sum_usage(records)
    return {
        "valid_repeat_latency_sec": {
            "mean": mean(durations) if durations else 0.0,
            "median": median(durations) if durations else 0.0,
            "total": sum(durations),
        },
        "operational_latency_sec_including_excluded_failures": sum(
            float(record.get("duration_sec") or 0.0) for record in records
        ),
        "excluded_api_failure_count": sum(
            bool(record.get("api_failure_excluded")) for record in records
        ),
        "model_call_count": sum(
            int((record.get("metadata") or {}).get("model_call_count") or 0)
            for record in records
        ),
        "tokens_including_excluded_failures": usage,
    }


def _cost(
    records: list[dict[str, Any]],
    pricing: dict[str, float | None],
) -> dict[str, Any]:
    reported = [
        float((record.get("usage") or {}).get("reported_cost_usd"))
        for record in records
        if (record.get("usage") or {}).get("reported_cost_usd") is not None
    ]
    usage = _sum_usage(records)
    rate_map = {
        "input_tokens": pricing["input_rate_per_million"],
        "output_tokens": pricing["output_rate_per_million"],
        "cache_read_tokens": pricing["cache_read_rate_per_million"],
        "cache_write_tokens": pricing["cache_write_rate_per_million"],
    }
    estimated = None
    if any(value is not None for value in rate_map.values()):
        estimated = sum(
            usage[token_name] * float(rate or 0.0) / 1_000_000
            for token_name, rate in rate_map.items()
        )
    return {
        "reported_cost_usd": sum(reported) if reported else None,
        "reported_cost_record_coverage": f"{len(reported)}/{len(records)}",
        "estimated_cost_usd": estimated,
        "pricing_per_million_tokens": pricing,
        "formula": (
            "sum(token_type_count * configured_rate_per_million / 1,000,000) "
            "over every provider attempt, including API-failed attempts"
        ),
    }


def _sum_usage(records: list[dict[str, Any]]) -> dict[str, int]:
    keys = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")
    return {
        key: sum(int((record.get("usage") or {}).get(key) or 0) for record in records)
        for key in keys
    }


def _rate(rows: list[dict[str, Any]], field: str) -> float:
    return sum(int(row[field]) for row in rows) / len(rows) if rows else 0.0


def _distribution(values: Iterable[float]) -> dict[str, float]:
    items = list(values)
    if not items:
        return {"mean": 0.0, "min": 0.0, "max": 0.0, "max_min_gap": 0.0}
    return {
        "mean": mean(items),
        "min": min(items),
        "max": max(items),
        "max_min_gap": max(items) - min(items),
    }


def render_sheetcopilot_report(report: dict[str, Any]) -> str:
    repeat_count = int(report.get("repeats") or len(report.get("per_repeat") or []))
    repeat_text = "one valid repeat" if repeat_count == 1 else f"{repeat_count} valid repeats"
    lines = [
        "# SheetCopilot Processing Evaluation",
        "",
        f"- Backend: `{report['backend']}`",
        f"- Model: `{report['model']}`",
        f"- Scope: `{report['scope']}` "
        f"({report['task_count']} tasks × {report['repeats']} repeats)",
        f"- Ground truth: `{report['ground_truth']['version']}`",
        "",
        "| Repeat | Exec@1 | Pass@1 |",
        "|---:|---:|---:|",
    ]
    for row in report["per_repeat"]:
        lines.append(
            f"| {row['repeat']} | {row['Exec@1']:.4f} | {row['Pass@1']:.4f} |"
        )
    lines.extend(["", "| Metric | Mean | Min | Max | Max-Min |", "|---|---:|---:|---:|---:|"])
    for name in ("Exec@1", "Pass@1"):
        value = report["aggregate"][name]
        lines.append(
            f"| {name} | {value['mean']:.4f} | {value['min']:.4f} | "
            f"{value['max']:.4f} | {value['max_min_gap']:.4f} |"
        )
    lines.extend(
        [
            "",
            "A50/A90 are N/A: generic file-editing agents do not emit SheetCopilot "
            "atomic-action plans, and CLI turns are not atomic actions.",
            "",
            f"Accuracy aggregates {repeat_text} per task. API-call failures are "
            "excluded from accuracy, but their latency, tokens, and cost remain "
            "in operational totals.",
            "",
        ]
    )
    return "\n".join(lines)


def render_sheetcopilot_comparison(comparison: dict[str, Any]) -> str:
    repeat_count = int((comparison.get("generation_identity") or {}).get("repeats") or 0)
    repeat_text = "one valid repeat" if repeat_count == 1 else f"{repeat_count} valid repeats"
    lines = [
        "# SheetCopilot Processing Comparison",
        "",
        f"Ground truth: `{comparison['ground_truth_version']}`",
        "",
        "| Backend | Model | Exec mean | Exec range | Pass mean | Pass range | "
        "Mean latency (s) | Estimated cost (USD) |",
        "|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    for row in comparison["rows"]:
        # Use one configured token-pricing formula for every backend. Mixing a
        # provider-reported value for one row with estimates for other rows is
        # not a like-for-like comparison.
        cost = row["estimated_cost_usd"]
        cost_text = "N/A" if cost is None else f"{cost:.4f}"
        lines.append(
            f"| {row['backend']} | {row['model']} | "
            f"{row['Exec@1']['mean']:.4f} | {row['Exec@1']['max_min_gap']:.4f} | "
            f"{row['Pass@1']['mean']:.4f} | {row['Pass@1']['max_min_gap']:.4f} | "
            f"{row['mean_valid_repeat_latency_sec']:.2f} | {cost_text} |"
        )
    lines.extend(
        [
            "",
            f"Each mean/range summarizes {repeat_text} per task. API-call failures "
            "are excluded from accuracy and retained in cost/efficiency totals.",
            "",
        ]
    )
    return "\n".join(lines)


class _ComparatorHandle:
    def __init__(self, function: Comparator, info: dict[str, Any]) -> None:
        self.function = function
        self.info = info
        self.object_checks: list[dict[str, Any]] = []
        self.object_checks_truncated = False

    def __call__(
        self,
        gt_path: Path,
        output_path: Path,
        check_board: dict[str, Any],
    ) -> tuple[Any, bool, str | None]:
        captured = io.StringIO()
        self.object_checks = []
        self.object_checks_truncated = False
        # The official outer matcher folds a single object mismatch into all
        # zeroes. Preserve its *original* per-object comparisons for diagnosis,
        # without extra COM reads, changing arguments, results or pass policy.
        # Official modules are loaded privately per context/worker.
        namespace = getattr(self.function, '__globals__', {})
        originals = {}
        def capture(function, kind):
            def observed(*args, **kwargs):
                value = function(*args, **kwargs)
                if len(self.object_checks) < 1000:
                    import copy
                    self.object_checks.append({'kind': kind, 'detail': copy.deepcopy(value)})
                else:
                    self.object_checks_truncated = True
                return value
            return observed
        if self.info.get('backend') == 'official_windows_excel_com_hidden':
            for name, kind in (('compare_charts', 'chart'), ('compare_format_conditions', 'conditional_format')):
                function = namespace.get(name)
                if callable(function):
                    originals[name] = function
                    namespace[name] = capture(function, kind)
        try:
            with contextlib.redirect_stdout(captured):
                value = self.function(gt_path, output_path, check_board)
        finally:
            namespace.update(originals)
        if isinstance(value, tuple) and len(value) >= 2:
            report, passed = value[0], bool(value[1])
        else:
            report, passed = {}, bool(value)
        diagnostic = captured.getvalue().strip()[:4000] or None
        return report, passed, diagnostic


class _ComparatorContext(AbstractContextManager[_ComparatorHandle]):
    def __init__(self, repo_root: Path, injected: Comparator | None, required: bool) -> None:
        self.repo_root = repo_root
        self.injected = injected
        self.required = required
        self.handle: _ComparatorHandle | None = None
        self._excel: Any = None
        self._excel_owned = False
        self._pythoncom: Any = None
        self._excel_runtime: Any = None
        self._excel_private: Any = None

    def __enter__(self) -> _ComparatorHandle:
        if self.injected is not None:
            identity = (
                f"{getattr(self.injected, '__module__', '')}:"
                f"{getattr(self.injected, '__qualname__', type(self.injected).__qualname__)}"
            )
            digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
            self.handle = _ComparatorHandle(
                self.injected,
                {"backend": "injected", "digest": digest, "official": False},
            )
            return self.handle
        if not self.required:
            self.handle = _ComparatorHandle(
                lambda *_args: ({}, False),
                {"backend": "not_required", "digest": "agent-failures-only", "official": True},
            )
            return self.handle
        if os.name == "nt":
            try:
                self.handle = self._enter_windows()
            except Exception as excel_error:
                self._cleanup_excel()
                if os.getenv("TABLEFLOW_SCORER_REQUIRE_EXCEL", "").casefold() in {"1", "true", "yes"}:
                    raise SheetCopilotRunError(
                        f"Required Microsoft Excel scorer unavailable: {excel_error}"
                    ) from excel_error
                try:
                    self.handle = self._enter_ubuntu()
                except Exception as fallback_error:
                    raise SheetCopilotRunError(
                        "Official scoring backend is unavailable: Excel COM could not "
                        f"start ({type(excel_error).__name__}: {excel_error}); official "
                        "Ubuntu comparator could not load "
                        f"({type(fallback_error).__name__}: {fallback_error})"
                    ) from excel_error
                self.handle.info["fallback_from"] = (
                    f"Excel COM unavailable: {type(excel_error).__name__}: {excel_error}"
                )
        else:
            self.handle = self._enter_ubuntu()
        return self.handle

    def _enter_windows(self) -> _ComparatorHandle:
        source = self.repo_root / "agent" / "utils" / "compare_sheets.py"
        if not source.is_file():
            raise FileNotFoundError(f"Official comparator not found: {source}")
        import pythoncom  # type: ignore
        import win32com.client as win32  # type: ignore

        pythoncom.CoInitialize()
        self._pythoncom = pythoncom
        spec = importlib.util.spec_from_file_location(
            f"sheetcopilot_compare_{uuid.uuid4().hex}", source
        )
        if spec is None or spec.loader is None:
            raise RuntimeError(f"Cannot load official comparator: {source}")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        from .scoring import _open_private_scoring_excel

        self._excel_private = tempfile.TemporaryDirectory(prefix="sheetcopilot-excel-")
        app, _pids, startup_method = _open_private_scoring_excel(
            win32, owned_pid_file=Path(self._excel_private.name) / "pid.json",
        )
        self._excel = app
        self._excel_owned = True
        application_root = Path(str(app.Path)).resolve()
        executable = application_root / "EXCEL.EXE"
        if not _is_microsoft_excel(application_root, executable):
            raise RuntimeError(f"Unverified scoring application: {executable}")
        self._excel = app
        app.Visible = False
        app.DisplayAlerts = False
        hidden = _HiddenExcelApplication(app)
        module.win32 = _Win32Proxy(hidden)
        digest = sha256_file(source)
        return _ComparatorHandle(
            module.compare_workbooks,
            {
                "backend": "official_windows_excel_com_hidden",
                "source": "agent/utils/compare_sheets.py",
                "digest": digest,
                "official": True,
                "application_verified": _is_microsoft_excel(application_root, executable),
                "application_path": str(application_root),
                "startup_method": startup_method,
                "executable": str(executable),
                "excel_version": str(app.Version),
                "excel_build": str(app.Build),
                "object_diagnostics": "official_individual_checks_v1",
            },
        )

    def _enter_ubuntu(self) -> _ComparatorHandle:
        agent_root = self.repo_root / "agent"
        source = agent_root / "ubuntu_eval" / "dispatcher.py"
        if not source.is_file():
            raise FileNotFoundError(f"Official Ubuntu comparator not found: {source}")
        sys.path.insert(0, str(agent_root))
        try:
            module = importlib.import_module("ubuntu_eval.dispatcher")
        finally:
            if sys.path[0] == str(agent_root):
                sys.path.pop(0)
        return _ComparatorHandle(
            module.compare_workbooks,
            {
                "backend": "official_ubuntu_hybrid",
                "source": "agent/ubuntu_eval/dispatcher.py",
                "digest": _directory_digest(agent_root / "ubuntu_eval"),
                "official": True,
            },
        )

    def __exit__(self, *args: object) -> None:
        self._cleanup_excel()

    def _cleanup_excel(self) -> None:
        if self._excel is not None:
            if self._excel_owned:
                try:
                    while self._excel.Workbooks.Count:
                        self._excel.Workbooks(1).Close(SaveChanges=False)
                except Exception:
                    pass
                try:
                    self._excel.Quit()
                except Exception:
                    pass
            self._excel = None
            self._excel_owned = False
        self.handle = None  # Release proxy/module closures before process exit.
        if self._pythoncom is not None:
            self._pythoncom.CoUninitialize()
            self._pythoncom = None
        if self._excel_private is not None:
            self._excel_private.cleanup()
            self._excel_private = None


def _is_microsoft_excel(application_root: Path, executable: Path) -> bool:
    """Return true only for the Microsoft Office Excel executable.

    WPS exposes the same ``Excel.Application`` ProgID and even an
    ``EXCEL.EXE`` filename.  The installed Office path is the stable local
    identity we can verify without trusting the COM object's self-reported
    product name.
    """

    root = str(application_root).casefold()
    return executable.is_file() and "microsoft office" in root and "wps" not in root


class _HiddenExcelApplication:
    def __init__(self, application: Any) -> None:
        object.__setattr__(self, "_application", application)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._application, name)

    def __setattr__(self, name: str, value: Any) -> None:
        if name == "Visible":
            self._application.Visible = False
            return
        setattr(self._application, name, value)


class _Win32Proxy:
    def __init__(self, application: _HiddenExcelApplication) -> None:
        self.application = application

    def Dispatch(self, _name: str) -> _HiddenExcelApplication:  # noqa: N802
        return self.application

    def DispatchEx(self, _name: str) -> _HiddenExcelApplication:  # noqa: N802
        return self.application


def _comparator_context(
    repo_root: Path,
    injected: Comparator | None,
    *,
    required: bool,
) -> _ComparatorContext:
    return _ComparatorContext(repo_root, injected, required)


def _directory_digest(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*.py")):
        digest.update(path.relative_to(root).as_posix().encode("utf-8"))
        digest.update(path.read_bytes())
    return digest.hexdigest()


def _write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    temporary.write_text(
        json.dumps(value, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, path)


def _read_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SheetCopilotRunError(f"Cannot read JSON {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise SheetCopilotRunError(f"Expected a JSON object: {path}")
    return value
