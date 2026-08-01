from __future__ import annotations

import argparse
import concurrent.futures
import csv
import json
import os
import re
import threading
import time
from collections import deque
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from processing_sdk_cc.internal.config import ProcessingClaudeSDKConfig
from processing_sdk_cc.internal.entry import ProcessingClaudeSDKEntry, ProcessingTask
from processing_sdk_cc.internal.runtime.memory_snapshot import build_memory_snapshot

try:
    from processing_sdk_cc.internal.bench.observe_run_diagnostics import observe_runs
except ModuleNotFoundError as exc:
    if exc.name != "processing_sdk_cc.internal.bench.observe_run_diagnostics":
        raise

    def observe_runs(*, root: Path, output_dir: Path) -> dict[str, Any]:
        return {
            "output_dir": str(output_dir),
            "summary": {
                "status": "unavailable",
                "reason": "observe_run_diagnostics module is not installed in this worktree",
                "root": str(root),
            },
        }


ROOT = Path(__file__).resolve().parents[3]
DEFAULT_OUT_ROOT = ROOT / "artifacts" / "processing_sdk_cc.internal_smoke"
DEFAULT_SB_BENCH_ROOT = ROOT.parent / "benchmarks"


def first_existing_path(*paths: Path) -> Path:
    for path in paths:
        if path.exists():
            return path
    return paths[0]


DEFAULT_RIT_ROOT = first_existing_path(
    ROOT / "data" / "RITBench_sample",
    ROOT.parent / "Dataflow-Table" / "data" / "RITBench_sample",
)
DEFAULT_SHEET_ROOT = first_existing_path(
    ROOT / "data" / "SpreadsheetBench_verified_400_public",
    ROOT.parent / "Dataflow-Table" / "data" / "SpreadsheetBench_verified_400_public",
)
DEFAULT_SHEET_V2_PUBLIC_ROOT = ROOT / "data" / "SpreadsheetBench_v2_public_tasks"
# External benchmark datasets — pre-converted to standard task format
DEFAULT_SHEETRM_ROOT = first_existing_path(
    ROOT.parent / "Dataflow-Table" / "data" / "SheetRM_180",
)
DEFAULT_FINCH_ROOT = first_existing_path(
    ROOT.parent / "Dataflow-Table" / "data" / "Finch_172",
)
DEFAULT_DACOMP_ROOT = first_existing_path(
    ROOT.parent / "Dataflow-Table" / "data" / "DAComp_100",
)
DEFAULT_MMTUCODEGEN_ROOT = first_existing_path(
    ROOT.parent / "Dataflow-Table" / "data" / "MMTU_CodeGen",
)
PUBLIC_TASK_TEXT_KEYS = ("target_en", "task", "instruction", "question", "task_text", "prompt", "objective", "description")
SENSITIVE_META_KEY_RE = re.compile(r"(gold|oracle|evaluator|expected|answer|ground_truth|groundtruth)", re.IGNORECASE)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


def probe_provider_ready(*, base_url: str, api_key: str, model: str, timeout_sec: int = 60) -> dict[str, Any]:
    from processing_sdk_cc.internal.bench.run_online_lesson_ablation import (
        probe_provider_ready as _probe_provider_ready,
    )

    return _probe_provider_ready(
        base_url=base_url,
        api_key=api_key,
        model=model,
        timeout_sec=timeout_sec,
    )


def resolve_path(value: str | Path, *, base: Path = ROOT) -> Path:
    path = Path(value)
    if path.is_absolute() or path.exists():
        return path
    rooted = base / path
    if rooted.exists():
        return rooted
    return path


def list_tasks(dataset_root: Path, dataset: str, *, limit: int = 0) -> list[str]:
    if dataset == "ritbench":
        tasks = sorted(path.name for path in dataset_root.iterdir() if path.is_dir() and path.name.startswith("T"))
    else:
        tasks = sorted(path.name for path in dataset_root.iterdir() if path.is_dir() and not path.name.startswith("_"))
    return tasks[:limit] if limit else tasks


def load_task_meta(task_dir: Path) -> dict[str, Any]:
    return json.loads((task_dir / "task_meta.json").read_text(encoding="utf-8"))


def load_task_text(task_dir: Path) -> str:
    return str(public_task_payload(task_dir).get("task_objective") or "")


def public_task_payload(task_dir: Path) -> dict[str, Any]:
    meta = load_task_meta(task_dir)
    objective = ""
    objective_source = ""
    for key in PUBLIC_TASK_TEXT_KEYS:
        value = meta.get(key)
        if value is not None and str(value).strip():
            objective = str(value).strip()
            objective_source = key
            break
    return {
        "schema_version": "dataflow.sdk_public_task_payload.v1",
        "task_objective": objective,
        "task_objective_source": objective_source,
        "sensitive_fields_redacted": sorted(
            key for key in meta.keys() if SENSITIVE_META_KEY_RE.search(str(key))
        ),
        "runtime_policy": [
            "This payload contains public task text already provided to the Agent.",
            "Gold, expected, oracle, answer, and evaluator-like fields are redacted and not copied here.",
        ],
    }


def raw_inputs(task_dir: Path) -> list[Path]:
    raw_dir = task_dir / "raw"
    return sorted(path for path in raw_dir.iterdir() if path.is_file())


def _attempt_output_files(attempt: Any, *, require_existing: bool = False) -> list[str]:
    execution = attempt.execution_result or {}
    files = [str(path) for path in execution.get("output_files") or []]
    if not require_existing:
        return files
    return [path for path in files if Path(path).is_file()]


def selected_output_file_selection(result: Any) -> dict[str, Any]:
    selected = result.selected_attempt
    if selected is not None:
        for attempt in result.attempts:
            if attempt.attempt_index == selected:
                return {
                    "policy": "selected_runtime_attempt",
                    "attempt_index": selected,
                    "runtime_accepted": True,
                    "output_files": _attempt_output_files(attempt),
                }
    for attempt in reversed(list(result.attempts or [])):
        execution = attempt.execution_result or {}
        if str(execution.get("returncode", "")).strip() not in {"0", "0.0"}:
            continue
        files = _attempt_output_files(attempt, require_existing=True)
        if files:
            return {
                "policy": "unaccepted_executed_artifact_fallback",
                "attempt_index": attempt.attempt_index,
                "runtime_accepted": False,
                "output_files": files,
            }
    return {
        "policy": "no_final_artifact",
        "attempt_index": None,
        "runtime_accepted": False,
        "output_files": [],
    }


def selected_output_files(result: Any) -> list[str]:
    return list(selected_output_file_selection(result).get("output_files") or [])


def offline_attempt_output_selections(result: Any) -> list[dict[str, Any]]:
    selections: list[dict[str, Any]] = []
    for attempt in list(result.attempts or []):
        files = _attempt_output_files(attempt, require_existing=True)
        if not files:
            continue
        execution = attempt.execution_result or {}
        selections.append(
            {
                "policy": "offline_attempt_artifact",
                "attempt_index": attempt.attempt_index,
                "runtime_accepted": attempt.attempt_index == result.selected_attempt,
                "execution_returncode": execution.get("returncode"),
                "output_files": files,
            }
        )
    return selections


def _attempt_infrastructure_kind(attempt: Any) -> str:
    execution = getattr(attempt, "execution_result", None) or {}
    returncode = execution.get("returncode")
    stderr = str(execution.get("stderr") or "").lower()
    summary = str(getattr(attempt, "payload_summary", "") or "").lower()
    reflection = getattr(attempt, "reflection_report", None) or {}
    stop_reasons = {str(item).casefold() for item in reflection.get("stop_reasons") or []}
    failure_families = {str(item).casefold() for item in reflection.get("failure_families") or []}
    if returncode in {124, "124", 124.0, "124.0"} or "timed out" in stderr or "timeout" in stderr:
        return "execution_timeout"
    if (
        "provider/runtime error" in summary
        or "provider query timed out" in summary
        or "api error" in summary
        or "provider_error" in failure_families
        or "provider_timeout" in stop_reasons
        or "provider_runtime_error_retry_later" in stop_reasons
    ):
        return "provider_error"
    script_path = str(getattr(attempt, "script_path", "") or "")
    if script_path and Path(script_path).is_file():
        try:
            if not Path(script_path).read_text(encoding="utf-8", errors="ignore").strip():
                return "provider_error"
        except OSError:
            pass
    return ""


def _evaluation_status(result: Any, attempt_selections: list[dict[str, Any]]) -> tuple[str, bool, list[str]]:
    valid_artifact = any(
        str(selection.get("execution_returncode")) in {"0", "0.0"}
        and bool(selection.get("output_files"))
        for selection in attempt_selections
    )
    events = [_attempt_infrastructure_kind(attempt) for attempt in list(result.attempts or [])]
    events = [event for event in events if event]
    if valid_artifact:
        return "scored", True, events
    substantive_execution_failure = any(
        (getattr(attempt, "execution_result", None) or {}).get("returncode") not in {None, 0, "0", 0.0, "0.0", 2, "2", 124, "124", 124.0, "124.0"}
        and _attempt_infrastructure_kind(attempt) == ""
        for attempt in list(result.attempts or [])
    )
    if not substantive_execution_failure and "execution_timeout" in events:
        return "unresolved_timeout", False, sorted(set(events))
    if not substantive_execution_failure and "provider_error" in events:
        return "unresolved_provider", False, sorted(set(events))
    return "scored_failure", True, sorted(set(events))


def pick_output_workbook(output_files: list[str]) -> str:
    for path in output_files:
        suffix = Path(path).suffix.lower()
        if suffix in {".xlsx", ".xlsm"} and Path(path).is_file():
            return path
    return ""


def score_rit(task_dir: Path, output_files: list[str]) -> dict[str, Any]:
    from tableflows.bench.offline_scorer import OfflineBenchmarkScorer

    return OfflineBenchmarkScorer(task_dir / "eval.py", enabled=True).score(output_files, finalized=True)


def score_spreadsheet(
    task_dir: Path,
    output_files: list[str],
    *,
    spreadsheetbench_data_root: Path,
    spreadsheetbench_eval_path: Path,
    excel_recalc: bool,
) -> dict[str, Any]:
    output_workbook = pick_output_workbook(output_files)
    recalc_report: dict[str, Any] = {"status": "skipped", "reason": "no workbook"}
    if output_workbook and excel_recalc:
        try:
            from processing_sdk_cc.internal.bench.excel_recalc import recalculate_with_excel_com

            recalc_report = recalculate_with_excel_com(output_workbook, enabled=True)
        except Exception as exc:
            recalc_report = {"status": "error", "error": repr(exc), "workbook": output_workbook}
    try:
        from processing_sdk_cc.internal.bench.spreadsheet_offline_scorer import SpreadsheetBenchOfflineScorer

        report = SpreadsheetBenchOfflineScorer(
            data_root=spreadsheetbench_data_root,
            eval_path=spreadsheetbench_eval_path,
            enabled=True,
        ).score(task_dir, output_workbook, finalized=True)
    except Exception as exc:
        report = {
            "source": "spreadsheetbench_offline_scorer",
            "provider_mode": "oracle",
            "visible_to_runtime": False,
            "used_for_repair": False,
            "score": 0.0,
            "success": False,
            "error": repr(exc),
            "output_path": output_workbook,
        }
    report["excel_recalc_report"] = recalc_report
    return report


def score_spreadsheet_v2(task_id: str, output_files: list[str], *, source_root: Path) -> dict[str, Any]:
    from processing_sdk_cc.internal.bench.spreadsheetbench_v2_offline_scorer import SpreadsheetBenchV2OfflineScorer

    return SpreadsheetBenchV2OfflineScorer(source_root=source_root, enabled=True).score(
        task_id,
        output_files,
        finalized=True,
    )


def run_one(
    *,
    dataset: str,
    dataset_root: Path,
    task_id: str,
    out_root: Path,
    config: ProcessingClaudeSDKConfig,
    spreadsheetbench_data_root: Path,
    spreadsheetbench_eval_path: Path,
    spreadsheetbench_v2_source_root: Path | None,
    excel_recalc: bool,
    sdk_semaphore: threading.Semaphore | None = None,
    run_dir_override: Path | None = None,
) -> dict[str, Any]:
    task_dir = dataset_root / task_id
    run_dir = run_dir_override or (out_root / dataset / task_id)
    public_task = public_task_payload(task_dir)
    task = ProcessingTask(
        task_id=task_id,
        task_objective=str(public_task.get("task_objective") or ""),
        input_paths=raw_inputs(task_dir),
        output_dir=run_dir,
        score_rule="" if dataset == "spreadsheetbench_v2" else str(load_task_meta(task_dir).get("score_rule") or ""),
    )
    started = time.time()
    if sdk_semaphore is None:
        result = ProcessingClaudeSDKEntry(config).run_task(task)
    else:
        with sdk_semaphore:
            result = ProcessingClaudeSDKEntry(config).run_task(task)
    output_selection = selected_output_file_selection(result)
    output_files = list(output_selection.get("output_files") or [])

    def score_files(files: list[str]) -> dict[str, Any]:
        if dataset == "ritbench":
            return score_rit(task_dir, files)
        if dataset == "spreadsheetbench":
            return score_spreadsheet(
                task_dir,
                files,
                spreadsheetbench_data_root=spreadsheetbench_data_root,
                spreadsheetbench_eval_path=spreadsheetbench_eval_path,
                excel_recalc=excel_recalc,
            )
        if dataset == "spreadsheetbench_v2":
            if spreadsheetbench_v2_source_root is None:
                raise ValueError("SpreadsheetBench v2 source root is required for post-run offline scoring")
            return score_spreadsheet_v2(task_id, files, source_root=spreadsheetbench_v2_source_root)
        from processing_sdk_cc.internal.bench.external_offline_scorer import score_external_task

        return score_external_task(dataset, task_dir, files)

    attempt_selections = offline_attempt_output_selections(result)
    evaluation_status, scored_task, infrastructure_events = _evaluation_status(result, attempt_selections)
    if not attempt_selections:
        attempt_selections = [dict(output_selection)]
    offline_attempt_reports: list[dict[str, Any]] = []
    for selection in attempt_selections:
        report = score_files(list(selection.get("output_files") or []))
        offline_attempt_reports.append(
            {
                "attempt_index": selection.get("attempt_index"),
                "runtime_accepted": bool(selection.get("runtime_accepted")),
                "execution_returncode": selection.get("execution_returncode"),
                "output_files": list(selection.get("output_files") or []),
                "benchmark_report": report,
            }
        )
    best_offline = max(
        offline_attempt_reports,
        key=lambda item: (
            float((item.get("benchmark_report") or {}).get("score") or 0.0),
            bool(item.get("runtime_accepted")),
            -(int(item.get("attempt_index") or 10**9)),
        ),
    )
    benchmark_report = dict(best_offline.get("benchmark_report") or {})
    if benchmark_report.get("scored") is False:
        scored_task = False
        evaluation_status = "unscored_no_deterministic_oracle"
    offline_output_selection = {
        "policy": "best_post_run_offline_attempt",
        "attempt_index": best_offline.get("attempt_index"),
        "runtime_accepted": bool(best_offline.get("runtime_accepted")),
        "output_files": list(best_offline.get("output_files") or []),
        "visible_to_runtime": False,
        "used_for_repair": False,
    }
    row = {
        "schema_version": "processing_sdk_cc.internal.benchmark_smoke.row.v1",
        "created_at": utc_now(),
        "dataset": dataset,
        "task_id": task_id,
        "task_objective": task.task_objective,
        "public_task": public_task,
        "model": config.model_name,
        "node_model_manifest": {
            "enabled": bool(config.node_model_routing),
            "orchestrator": config.model_name,
            "analysis_model": config.analysis_model or config.model_name,
            "fast_model": config.fast_model or config.model_name,
        },
        "public_finalizer_mode": str(config.public_finalizer_mode),
        "runtime_success": result.success,
        "selected_attempt": result.selected_attempt,
        "offline_success": bool(benchmark_report.get("success")),
        "offline_score": float(benchmark_report.get("score") or 0.0),
        "scored_task": scored_task,
        "evaluation_status": evaluation_status,
        "infrastructure_events": infrastructure_events,
        "elapsed_sec": time.time() - started,
        "run_dir": str(run_dir),
        "transcript_path": result.transcript_path,
        "output_files": output_files,
        "output_selection": output_selection,
        "offline_output_selection": offline_output_selection,
        "offline_attempt_reports": offline_attempt_reports,
        "benchmark_report": benchmark_report,
        "sdk_usage": result.sdk_usage,
        "latency_breakdown": result.latency_breakdown,
        "experience_replay_summary": result.experience_replay_summary,
        "memory_attribution": result.memory_attribution,
        "runtime_result": result.to_dict(),
    }
    write_json(run_dir / "benchmark_smoke_row.json", row)
    return row


def write_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = [
        "dataset",
        "task_id",
        "model",
        "public_finalizer_mode",
        "runtime_success",
        "selected_attempt",
        "output_selection_policy",
        "output_selection_attempt",
        "offline_success",
        "offline_score",
        "task_text_available",
        "elapsed_sec",
        "experience_replay_family",
        "experience_replay_total_chars",
        "memory_snapshot_hash",
        "selected_skill_count",
        "selected_lesson_count",
        "run_dir",
        "transcript_path",
    ]
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            replay_summary = row.get("experience_replay_summary") or {}
            replay_compaction = replay_summary.get("compaction") if isinstance(replay_summary, dict) else {}
            row_for_csv = {field: row.get(field) for field in fields}
            output_selection = row.get("output_selection") if isinstance(row.get("output_selection"), dict) else {}
            row_for_csv["output_selection_policy"] = output_selection.get("policy") if output_selection else ""
            row_for_csv["output_selection_attempt"] = output_selection.get("attempt_index") if output_selection else ""
            row_for_csv["task_text_available"] = bool(row.get("task_objective"))
            row_for_csv["experience_replay_family"] = replay_summary.get("family") if isinstance(replay_summary, dict) else ""
            row_for_csv["experience_replay_total_chars"] = (
                replay_compaction.get("emitted_total_chars") if isinstance(replay_compaction, dict) else ""
            )
            memory_attribution = row.get("memory_attribution") or {}
            memory_counts = memory_attribution.get("counts") if isinstance(memory_attribution, dict) else {}
            row_for_csv["memory_snapshot_hash"] = (
                memory_attribution.get("memory_snapshot_hash") if isinstance(memory_attribution, dict) else ""
            )
            row_for_csv["selected_skill_count"] = (
                memory_counts.get("selected_skill_count") if isinstance(memory_counts, dict) else ""
            )
            row_for_csv["selected_lesson_count"] = (
                memory_counts.get("selected_lesson_count") if isinstance(memory_counts, dict) else ""
            )
            writer.writerow(row_for_csv)


def generation_mode_label(config: ProcessingClaudeSDKConfig, *, fresh_online: bool) -> str:
    if fresh_online:
        return "fresh_online"
    if config.script_replay_only:
        return "script_replay_only"
    return "online_or_replay"


def write_provider_blocked_summary(
    *,
    out_root: Path,
    dataset: str,
    args: argparse.Namespace,
    config: ProcessingClaudeSDKConfig,
    task_ids: list[str],
    provider_preflight: dict[str, Any],
    memory_snapshot: dict[str, Any],
) -> dict[str, Any]:
    summary = {
        "schema_version": "processing_sdk_cc.internal.benchmark_smoke.summary.v1",
        "created_at": utc_now(),
        "dataset": dataset,
        "task_count": len(task_ids),
        "offline_success": 0,
        "offline_accuracy": 0.0,
        "runtime_success": 0,
        "generation_mode": generation_mode_label(config, fresh_online=bool(args.fresh_online)),
        "script_replay_enabled": bool(config.script_replay_enabled),
        "script_replay_only": bool(config.script_replay_only),
        "public_finalizer_mode": str(config.public_finalizer_mode),
        "general_capability_boundary": (
            "contract_only/off summaries do not use semantic-mutating public finalizers."
        ),
        "explicit_subagent_prepass": bool(config.explicit_subagent_prepass),
        "subagent_max_turns": int(config.subagent_max_turns),
        "provider_timeout_sec": int(getattr(args, "provider_timeout_sec", 300)),
        "provider_task_timeout_sec": int(getattr(args, "provider_task_timeout_sec", 600)),
        "provider_retries": int(getattr(args, "provider_retries", 5)),
        "provider_rpm_limit": int(getattr(args, "provider_rpm_limit", 0)),
        "incremental_provider_retries": int(getattr(args, "incremental_provider_retries", 9)),
        "provider_error_extra_attempts": int(getattr(args, "provider_error_extra_attempts", 1)),
        "model": config.model_name,
        "output_root": str(out_root),
        "provider_preflight": provider_preflight,
        "provider_blocked": True,
        "memory_snapshot": memory_snapshot,
        "status": "provider_preflight_failed",
        "rows": [],
        "claim_limits": [
            "No benchmark task was executed because provider preflight failed.",
            "This report must not be interpreted as Agent accuracy.",
            "The provider error is tracked separately from task failure.",
        ],
    }
    write_json(out_root / dataset / "provider_preflight.json", provider_preflight)
    write_json(out_root / dataset / "summary.json", summary)
    return summary


def build_parser() -> argparse.ArgumentParser:
    default_config = ProcessingClaudeSDKConfig()
    default_semantic_gate = os.getenv("DF_PROCESSING_SDK_SEMANTIC_GATE", "0") not in {
        "0",
        "false",
        "False",
        "no",
        "off",
    }
    parser = argparse.ArgumentParser(description="Run a small benchmark smoke through the cleaned processing_sdk_cc.internal route.")
    parser.add_argument("--dataset", choices=["ritbench", "spreadsheetbench", "spreadsheetbench_v2", "sheetrm", "finch", "dacomp", "mmtu_codegen"], required=True)
    parser.add_argument("--dataset-root", default="")
    parser.add_argument("--tasks", nargs="*", default=[])
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--output-root", default=str(DEFAULT_OUT_ROOT / utc_now().replace(":", "").replace("+", "Z")))
    parser.add_argument("--model", default=os.getenv("DF_PROCESSING_SDK_MODEL", "claude-sonnet-4-6-thinking"))
    parser.add_argument(
        "--analysis-model",
        default=default_config.analysis_model,
        help="Model for intent/plan/optimizer/rule-binding specialist nodes.",
    )
    parser.add_argument(
        "--fast-model",
        default=default_config.fast_model,
        help="Model for projection/review/code/finalizer specialist nodes.",
    )
    parser.add_argument(
        "--no-node-model-routing",
        action="store_true",
        help="Use the primary model for every specialist node (A/B control).",
    )
    parser.add_argument("--base-url", default=default_config.base_url)
    parser.add_argument("--api-key", default=default_config.api_key)
    parser.add_argument("--repair-rounds", type=int, default=int(os.getenv("DF_PROCESSING_SDK_REPAIR_ROUNDS", "1")))
    parser.add_argument("--max-turns", type=int, default=int(os.getenv("DF_PROCESSING_SDK_MAX_TURNS", "24")))
    parser.add_argument("--subagent-max-turns", type=int, default=int(os.getenv("DF_PROCESSING_SDK_SUBAGENT_MAX_TURNS", "10")))
    parser.add_argument(
        "--no-explicit-subagent-prepass",
        action="store_true",
        help="Skip explicit specialist prepass calls for low-latency worker probes; the main SDK agent still runs.",
    )
    parser.add_argument(
        "--incremental-execution",
        choices=["off", "auto", "force"],
        default=os.getenv("DF_PROCESSING_SDK_INCREMENTAL_EXECUTION", "auto"),
        help="Route complex CSV tasks through Typed IR step generation and checkpoint execution.",
    )
    parser.add_argument(
        "--incremental-step-repairs",
        type=int,
        default=int(os.getenv("DF_PROCESSING_SDK_INCREMENTAL_STEP_REPAIRS", "2")),
        help="Local repair attempts for a failed incremental node.",
    )
    parser.add_argument(
        "--incremental-provider-retries",
        type=int,
        default=int(os.getenv("DF_PROCESSING_SDK_INCREMENTAL_PROVIDER_RETRIES", "9")),
        help="Network retries inside each incremental provider call; 9 means at most 10 requests.",
    )
    parser.add_argument(
        "--no-incremental-fast-steps",
        action="store_true",
        help="Use the primary model instead of the fast model for simple incremental nodes.",
    )
    # LATENCY OPTIMIZATION: these flags expose a reproducible fusion A/B at
    # the benchmark boundary without changing task prompts or scorer behavior.
    parser.add_argument(
        "--no-incremental-fusion",
        action="store_true",
        help="Keep one physical checkpoint stage per logical IR node for latency ablations.",
    )
    parser.add_argument(
        "--incremental-max-fused-nodes",
        type=int,
        default=int(os.getenv("DF_PROCESSING_SDK_INCREMENTAL_MAX_FUSED_NODES", "3")),
        help="Maximum compatible logical operations compiled into one physical stage.",
    )
    parser.add_argument("--provider-timeout-sec", type=int, default=int(os.getenv("DF_PROCESSING_SDK_PROVIDER_TIMEOUT_SEC", "300")))
    parser.add_argument(
        "--provider-task-timeout-sec",
        type=int,
        default=int(os.getenv("DF_PROCESSING_SDK_PROVIDER_TASK_TIMEOUT_SEC", "0")),
        help=(
            "Optional hard timeout around the whole SDK provider task call. "
            "Use this for unstable proxies that can hang before query-level timeout starts; 0 disables it."
        ),
    )
    parser.add_argument("--provider-retries", type=int, default=int(os.getenv("DF_PROCESSING_SDK_PROVIDER_RETRIES", "5")))
    parser.add_argument(
        "--provider-rpm-limit",
        type=int,
        default=int(os.getenv("DF_PROCESSING_SDK_PROVIDER_RPM_LIMIT", "0")),
        help="Process-wide evenly paced request-per-minute limit for OpenAI-compatible calls; 0 disables it.",
    )
    parser.add_argument(
        "--provider-error-extra-attempts",
        type=int,
        default=int(os.getenv("DF_PROCESSING_SDK_PROVIDER_ERROR_EXTRA_ATTEMPTS", "1")),
        help="Extra full attempts allowed after provider/runtime errors; set 0 for bounded live diagnostics.",
    )
    parser.add_argument(
        "--provider-retry-delay-sec",
        type=float,
        default=float(os.getenv("DF_PROCESSING_SDK_PROVIDER_RETRY_DELAY_SEC", "15")),
    )
    parser.add_argument(
        "--skip-provider-preflight",
        action="store_true",
        help="Do not call /v1/messages before online execution.",
    )
    parser.add_argument(
        "--allow-provider-not-ready",
        action="store_true",
        help="Write a provider-blocked summary but return exit code 0 when preflight fails.",
    )
    parser.add_argument("--prepass-required", action="store_true", help="Fail tasks when explicit SDK subagent prepasses fail.")
    parser.add_argument(
        "--semantic-gate",
        dest="semantic_gate",
        action="store_true",
        default=default_semantic_gate,
        help="Make public semantic blockers reject runtime acceptance and route to bounded repair.",
    )
    parser.add_argument(
        "--no-semantic-gate",
        dest="semantic_gate",
        action="store_false",
        help="Disable public semantic blockers for diagnostic ablations only.",
    )
    parser.add_argument("--max-workers", type=int, default=1)
    parser.add_argument(
        "--sdk-concurrency",
        type=int,
        default=int(os.getenv("DF_PROCESSING_SDK_TASK_CONCURRENCY", "0")),
        help=(
            "Maximum number of live Claude Agent SDK task sessions. The task queue may be larger; "
            "0 uses --max-workers."
        ),
    )
    parser.add_argument(
        "--task-retries",
        type=int,
        default=int(os.getenv("DF_PROCESSING_SDK_TASK_RETRIES", "0")),
        help="Fresh whole-task retries after a failed scored attempt; retries are queued fairly.",
    )
    parser.add_argument(
        "--fresh-online",
        action="store_true",
        help="Force fresh provider generation: disables script/artifact replay even if replay env vars are set.",
    )
    parser.add_argument("--script-replay", action="store_true")
    parser.add_argument("--script-replay-library", default=os.getenv("DF_PROCESSING_SDK_SCRIPT_REPLAY_LIBRARY", ""))
    parser.add_argument(
        "--script-replay-only",
        action="store_true",
        help="Validate public-fingerprint script replay without any provider/model call.",
    )
    parser.add_argument(
        "--public-finalizer-mode",
        choices=["contract_only", "off"],
        default=default_config.public_finalizer_mode,
        help="Production finalizer policy. Neither mode performs semantic output mutation.",
    )
    parser.add_argument(
        "--spreadsheetbench-data-root",
        default=str(DEFAULT_SB_BENCH_ROOT / "SpreadsheetBench_data" / "spreadsheetbench_verified_400"),
    )
    parser.add_argument(
        "--spreadsheetbench-eval-path",
        default=str(DEFAULT_SB_BENCH_ROOT / "SpreadsheetBench-main" / "evaluation" / "evaluation.py"),
    )
    parser.add_argument(
        "--spreadsheetbench-v2-source-root",
        default="",
        help=(
            "Official SpreadsheetBench v2 root used only by the post-run offline scorer. "
            "It is never copied into a task, prompt, repair context, or runtime workspace."
        ),
    )
    parser.add_argument("--no-excel-recalc", action="store_true")
    return parser


def main() -> None:
    args = build_parser().parse_args()
    _dataset_root_map = {
        "ritbench": DEFAULT_RIT_ROOT,
        "spreadsheetbench": DEFAULT_SHEET_ROOT,
        "spreadsheetbench_v2": DEFAULT_SHEET_V2_PUBLIC_ROOT,
        "sheetrm": DEFAULT_SHEETRM_ROOT,
        "finch": DEFAULT_FINCH_ROOT,
        "dacomp": DEFAULT_DACOMP_ROOT,
        "mmtu_codegen": DEFAULT_MMTUCODEGEN_ROOT,
    }
    dataset_root = resolve_path(args.dataset_root) if args.dataset_root else _dataset_root_map.get(args.dataset, DEFAULT_RIT_ROOT)
    if args.dataset == "spreadsheetbench_v2" and not args.spreadsheetbench_v2_source_root:
        raise SystemExit("--spreadsheetbench-v2-source-root is required for dataset=spreadsheetbench_v2")
    task_ids = list(args.tasks) if args.tasks else list_tasks(dataset_root, args.dataset, limit=args.limit)
    out_root = Path(args.output_root)
    os.environ["DF_PROCESSING_SDK_PROVIDER_TIMEOUT_SEC"] = str(max(0, int(args.provider_timeout_sec)))
    os.environ["DF_PROCESSING_SDK_PROVIDER_TASK_TIMEOUT_SEC"] = str(max(0, int(args.provider_task_timeout_sec)))
    os.environ["DF_PROCESSING_SDK_PROVIDER_RETRIES"] = str(max(0, int(args.provider_retries)))
    os.environ["DF_PROCESSING_SDK_PROVIDER_RPM_LIMIT"] = str(max(0, int(args.provider_rpm_limit)))
    os.environ["DF_PROCESSING_SDK_PROVIDER_ERROR_EXTRA_ATTEMPTS"] = str(max(0, int(args.provider_error_extra_attempts)))
    os.environ["DF_PROCESSING_SDK_PROVIDER_RETRY_DELAY_SEC"] = str(max(0.0, float(args.provider_retry_delay_sec)))
    os.environ["DF_PROCESSING_SDK_PREPASS_REQUIRED"] = "1" if args.prepass_required else "0"
    os.environ["DF_PROCESSING_SDK_EXPLICIT_SUBAGENT_PREPASS"] = "0" if args.no_explicit_subagent_prepass else "1"
    os.environ["DF_PROCESSING_SDK_INCREMENTAL_EXECUTION"] = str(args.incremental_execution)
    os.environ["DF_PROCESSING_SDK_INCREMENTAL_STEP_REPAIRS"] = str(max(0, int(args.incremental_step_repairs)))
    os.environ["DF_PROCESSING_SDK_INCREMENTAL_PROVIDER_RETRIES"] = str(
        max(0, int(args.incremental_provider_retries))
    )
    os.environ["DF_PROCESSING_SDK_INCREMENTAL_FAST_STEPS"] = "0" if args.no_incremental_fast_steps else "1"
    os.environ["DF_PROCESSING_SDK_INCREMENTAL_FUSION"] = "0" if args.no_incremental_fusion else "1"
    os.environ["DF_PROCESSING_SDK_INCREMENTAL_MAX_FUSED_NODES"] = str(
        max(1, int(args.incremental_max_fused_nodes))
    )
    os.environ["DF_PROCESSING_SDK_SEMANTIC_GATE"] = "1" if args.semantic_gate else "0"
    if args.fresh_online and (args.script_replay or args.script_replay_only or args.script_replay_library):
        raise SystemExit("--fresh-online cannot be combined with script replay flags")
    os.environ["DF_PROCESSING_SDK_SCRIPT_REPLAY"] = "0" if args.fresh_online else ("1" if args.script_replay else "0")
    os.environ["DF_PROCESSING_SDK_SCRIPT_REPLAY_ONLY"] = "0" if args.fresh_online else ("1" if args.script_replay_only else "0")
    os.environ["DF_PROCESSING_SDK_PUBLIC_FINALIZER_MODE"] = str(args.public_finalizer_mode)
    config = ProcessingClaudeSDKConfig(
        model_name=args.model,
        base_url=args.base_url,
        api_key=args.api_key,
        analysis_model=args.analysis_model,
        fast_model=args.fast_model,
        node_model_routing=not bool(args.no_node_model_routing),
        max_turns=args.max_turns,
        subagent_max_turns=args.subagent_max_turns,
        repair_rounds=args.repair_rounds,
        output_root=out_root,
        script_replay_enabled=False if args.fresh_online else bool(args.script_replay or args.script_replay_only),
        script_replay_library=None if args.fresh_online else (resolve_path(args.script_replay_library) if args.script_replay_library else None),
        script_replay_only=False if args.fresh_online else bool(args.script_replay_only),
        public_finalizer_mode=str(args.public_finalizer_mode),
        explicit_subagent_prepass=not bool(args.no_explicit_subagent_prepass),
        semantic_acceptance_gate=bool(args.semantic_gate),
        incremental_execution=str(args.incremental_execution),
        incremental_step_repairs=max(0, int(args.incremental_step_repairs)),
        incremental_fast_steps=not bool(args.no_incremental_fast_steps),
        incremental_fusion=not bool(args.no_incremental_fusion),
        incremental_max_fused_nodes=max(1, int(args.incremental_max_fused_nodes)),
    )
    memory_snapshot = build_memory_snapshot()
    provider_preflight: dict[str, Any] | None = None
    if not args.skip_provider_preflight and not config.script_replay_only:
        provider_preflight = probe_provider_ready(
            base_url=config.base_url,
            api_key=config.api_key,
            model=config.model_name,
            timeout_sec=max(1, int(args.provider_timeout_sec)),
        )
        write_json(out_root / args.dataset / "provider_preflight.json", provider_preflight)
        if provider_preflight.get("ready") is not True:
            summary = write_provider_blocked_summary(
                out_root=out_root,
                dataset=args.dataset,
                args=args,
                config=config,
                task_ids=task_ids,
                provider_preflight=provider_preflight,
                memory_snapshot=memory_snapshot,
            )
            print(json.dumps({k: v for k, v in summary.items() if k != "rows"}, ensure_ascii=False, indent=2))
            if not args.allow_provider_not_ready:
                raise SystemExit(2)
            return
    # Keep a large fair task queue while bounding live Claude/Bun sessions.
    # Each completed failure is appended to the queue tail, so all first-pass
    # tasks get a turn before a noisy task consumes its retry budget.
    queue: deque[tuple[str, int]] = deque((str(task_id), 1) for task_id in task_ids)
    max_task_workers = max(1, int(args.max_workers))
    sdk_concurrency = max_task_workers if int(args.sdk_concurrency) <= 0 else max(1, int(args.sdk_concurrency))
    max_task_attempts = max(1, int(args.task_retries) + 1)
    sdk_semaphore = threading.BoundedSemaphore(sdk_concurrency)
    best_rows: dict[str, dict[str, Any]] = {}
    retry_history: dict[str, list[dict[str, Any]]] = {str(task_id): [] for task_id in task_ids}

    def _row_quality(row: dict[str, Any], attempt_index: int) -> tuple[float, int, int, int]:
        return (
            float(row.get("offline_score") or 0.0),
            int(bool(row.get("offline_success"))),
            int(bool(row.get("runtime_success"))),
            -int(attempt_index),
        )

    def _exception_row(task_id: str, attempt_index: int, exc: BaseException, run_dir: Path) -> dict[str, Any]:
        error = f"{type(exc).__name__}: {exc}"
        write_json(run_dir / "scheduler_exception.json", {"task_id": task_id, "attempt": attempt_index, "error": error})
        return {
            "schema_version": "processing_sdk_cc.internal.benchmark_smoke.row.v1",
            "created_at": utc_now(),
            "dataset": args.dataset,
            "task_id": task_id,
            "task_objective": "",
            "public_task": {},
            "model": config.model_name,
            "public_finalizer_mode": str(config.public_finalizer_mode),
            "runtime_success": False,
            "selected_attempt": None,
            "offline_success": False,
            "offline_score": 0.0,
            "scored_task": False,
            "evaluation_status": "provider_or_scheduler_error",
            "infrastructure_events": [error],
            "elapsed_sec": 0.0,
            "run_dir": str(run_dir),
            "transcript_path": "",
            "output_files": [],
            "output_selection": {},
            "offline_output_selection": {},
            "offline_attempt_reports": [],
            "benchmark_report": {"success": False, "score": 0.0, "error": error},
            "sdk_usage": {},
            "experience_replay_summary": {},
            "memory_attribution": {},
            "runtime_result": {},
        }

    in_flight: dict[concurrent.futures.Future[dict[str, Any]], tuple[str, int, Path]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_task_workers) as pool:
        while queue or in_flight:
            while queue and len(in_flight) < max_task_workers:
                task_id, attempt_index = queue.popleft()
                attempt_dir = out_root / args.dataset / task_id / f"attempt_{attempt_index:02d}"
                future = pool.submit(
                    run_one,
                    dataset=args.dataset,
                    dataset_root=dataset_root,
                    task_id=task_id,
                    out_root=out_root,
                    config=config,
                    spreadsheetbench_data_root=Path(args.spreadsheetbench_data_root),
                    spreadsheetbench_eval_path=Path(args.spreadsheetbench_eval_path),
                    spreadsheetbench_v2_source_root=(
                        resolve_path(args.spreadsheetbench_v2_source_root)
                        if args.spreadsheetbench_v2_source_root
                        else None
                    ),
                    excel_recalc=not args.no_excel_recalc,
                    sdk_semaphore=sdk_semaphore,
                    run_dir_override=attempt_dir,
                )
                in_flight[future] = (task_id, attempt_index, attempt_dir)
            if not in_flight:
                continue
            done, _ = concurrent.futures.wait(
                list(in_flight),
                return_when=concurrent.futures.FIRST_COMPLETED,
            )
            for future in done:
                task_id, attempt_index, attempt_dir = in_flight.pop(future)
                try:
                    row = future.result()
                except Exception as exc:
                    row = _exception_row(task_id, attempt_index, exc, attempt_dir)
                row["scheduler_attempt"] = attempt_index
                retryable = not bool(row.get("offline_success")) and row.get("evaluation_status") != "unscored_no_deterministic_oracle"
                history_item = {
                    "attempt": attempt_index,
                    "runtime_success": bool(row.get("runtime_success")),
                    "offline_success": bool(row.get("offline_success")),
                    "offline_score": float(row.get("offline_score") or 0.0),
                    "scored_task": bool(row.get("scored_task", True)),
                    "evaluation_status": row.get("evaluation_status"),
                    "run_dir": row.get("run_dir"),
                    "elapsed_sec": round(float(row.get("elapsed_sec") or 0.0), 2),
                    "retryable": retryable,
                }
                retry_history.setdefault(task_id, []).append(history_item)
                current = best_rows.get(task_id)
                if current is None or _row_quality(row, attempt_index) > _row_quality(
                    current, int(current.get("scheduler_attempt") or 1)
                ):
                    best_rows[task_id] = row
                if retryable and attempt_index < max_task_attempts:
                    queue.append((task_id, attempt_index + 1))
                else:
                    final_row = dict(best_rows[task_id])
                    final_row["retry_history"] = list(retry_history.get(task_id) or [])
                    write_json(out_root / args.dataset / task_id / "benchmark_smoke_row.json", final_row)
                print(
                    json.dumps(
                        {
                            "dataset": row["dataset"],
                            "task_id": row["task_id"],
                            "attempt": attempt_index,
                            "runtime_success": row["runtime_success"],
                            "offline_success": row["offline_success"],
                            "offline_score": row["offline_score"],
                            "evaluation_status": row.get("evaluation_status"),
                            "scored_task": row.get("scored_task"),
                            "retry_scheduled": retryable and attempt_index < max_task_attempts,
                            "queue_pending": len(queue),
                            "active_tasks": len(in_flight),
                            "sdk_concurrency": sdk_concurrency,
                            "elapsed_sec": round(float(row["elapsed_sec"]), 2),
                        },
                        ensure_ascii=False,
                    ),
                    flush=True,
                )
    rows = [best_rows[str(task_id)] for task_id in task_ids if str(task_id) in best_rows]
    for row in rows:
        row["retry_history"] = list(retry_history.get(str(row.get("task_id"))) or [])
    rows.sort(key=lambda item: str(item.get("task_id")))
    success = sum(1 for row in rows if row.get("offline_success"))
    scored_rows = [row for row in rows if row.get("scored_task", True)]
    unresolved_rows = [
        row
        for row in rows
        if not row.get("scored_task", True)
        and (
            str(row.get("evaluation_status") or "").startswith("unresolved_")
            or row.get("evaluation_status") == "provider_or_scheduler_error"
        )
    ]
    unscored_rows = [
        row
        for row in rows
        if not row.get("scored_task", True) and row not in unresolved_rows
    ]
    summary = {
        "schema_version": "processing_sdk_cc.internal.benchmark_smoke.summary.v1",
        "created_at": utc_now(),
        "dataset": args.dataset,
        "task_count": len(rows),
        "offline_success": success,
        "offline_accuracy": success / len(scored_rows) if scored_rows else 0.0,
        "raw_offline_accuracy": success / len(rows) if rows else 0.0,
        "scored_task_count": len(scored_rows),
        "unresolved_infrastructure_count": len(unresolved_rows),
        "unresolved_infrastructure_tasks": [str(row.get("task_id")) for row in unresolved_rows],
        "unresolved_infrastructure_policy": "timeouts and provider/empty-script attempts are retried and excluded until a valid artifact attempt exists",
        "unscored_task_count": len(unscored_rows),
        "unscored_tasks": [str(row.get("task_id")) for row in unscored_rows],
        "runtime_success": sum(1 for row in rows if row.get("runtime_success")),
        "generation_mode": generation_mode_label(config, fresh_online=bool(args.fresh_online)),
        "script_replay_enabled": bool(config.script_replay_enabled),
        "script_replay_only": bool(config.script_replay_only),
        "public_finalizer_mode": str(config.public_finalizer_mode),
        "general_capability_boundary": (
            "contract_only/off summaries do not use semantic-mutating public finalizers."
        ),
        "semantic_acceptance_gate": bool(config.semantic_acceptance_gate),
        "explicit_subagent_prepass": bool(config.explicit_subagent_prepass),
        "subagent_max_turns": int(config.subagent_max_turns),
        "provider_timeout_sec": int(args.provider_timeout_sec),
        "provider_task_timeout_sec": int(args.provider_task_timeout_sec),
        "provider_retries": int(args.provider_retries),
        "provider_rpm_limit": int(args.provider_rpm_limit),
        "provider_error_extra_attempts": int(args.provider_error_extra_attempts),
        "task_retries": int(args.task_retries),
        "task_queue_workers": int(args.max_workers),
        "sdk_task_concurrency": int(sdk_concurrency),
        "model": config.model_name,
        "node_model_manifest": {
            "enabled": bool(config.node_model_routing),
            "orchestrator": config.model_name,
            "analysis_model": config.analysis_model or config.model_name,
            "fast_model": config.fast_model or config.model_name,
        },
        "incremental_execution": str(config.incremental_execution),
        "incremental_step_repairs": int(config.incremental_step_repairs),
        "incremental_provider_retries": int(args.incremental_provider_retries),
        "incremental_fast_steps": bool(config.incremental_fast_steps),
        "incremental_fusion": bool(config.incremental_fusion),
        "incremental_max_fused_nodes": int(config.incremental_max_fused_nodes),
        "output_root": str(out_root),
        "provider_preflight": provider_preflight,
        "provider_blocked": False,
        "memory_snapshot": memory_snapshot,
        "rows": rows,
    }
    write_json(out_root / args.dataset / "summary.json", summary)
    write_csv(out_root / args.dataset / "summary.csv", rows)
    diagnostics = observe_runs(
        root=out_root / args.dataset,
        output_dir=out_root / args.dataset / "observation_diagnostics",
    )
    summary["observation_diagnostics"] = {
        "output_dir": diagnostics["output_dir"],
        "summary": diagnostics["summary"],
    }
    write_json(out_root / args.dataset / "summary.json", summary)
    print(json.dumps({k: v for k, v in summary.items() if k != "rows"}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
