from __future__ import annotations

import argparse
import concurrent.futures
import csv
import json
import os
import time
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from tableflow.processing.config import ProcessingClaudeSDKConfig
from tableflow.processing.entry import ProcessingClaudeSDKEntry, ProcessingTask


ROOT = Path(__file__).resolve().parents[3]
DEFAULT_RIT_ROOT = ROOT / "data" / "RITBench_sample"
DEFAULT_SHEET_ROOT = ROOT / "data" / "SpreadsheetBench_verified_400_public"
DEFAULT_OUT_ROOT = ROOT / "artifacts" / "tableflow.processing.internal_smoke"
DEFAULT_SB_BENCH_ROOT = ROOT.parent / "benchmarks"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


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
        tasks = sorted(path.name for path in dataset_root.iterdir() if path.is_dir())
    return tasks[:limit] if limit else tasks


def load_task_meta(task_dir: Path) -> dict[str, Any]:
    return json.loads((task_dir / "task_meta.json").read_text(encoding="utf-8"))


def load_task_text(task_dir: Path) -> str:
    meta = load_task_meta(task_dir)
    return str(meta.get("target_en") or meta.get("task") or meta.get("instruction") or "")


def raw_inputs(task_dir: Path) -> list[Path]:
    raw_dir = task_dir / "raw"
    return sorted(path for path in raw_dir.iterdir() if path.is_file())


def selected_output_files(result: Any) -> list[str]:
    selected = result.selected_attempt
    if selected is None:
        return []
    for attempt in result.attempts:
        if attempt.attempt_index == selected:
            execution = attempt.execution_result or {}
            return [str(path) for path in execution.get("output_files") or []]
    return []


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
            from tableflow.processing.experiments.spreadsheet90.run_spreadsheet_direct import recalculate_with_excel_com

            recalc_report = recalculate_with_excel_com(output_workbook, enabled=True)
        except Exception as exc:
            recalc_report = {"status": "error", "error": repr(exc), "workbook": output_workbook}
    try:
        from tableflow.processing.experiments.spreadsheet90.offline_scorer import SpreadsheetBenchOfflineScorer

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


def run_one(
    *,
    dataset: str,
    dataset_root: Path,
    task_id: str,
    out_root: Path,
    config: ProcessingClaudeSDKConfig,
    spreadsheetbench_data_root: Path,
    spreadsheetbench_eval_path: Path,
    excel_recalc: bool,
) -> dict[str, Any]:
    task_dir = dataset_root / task_id
    run_dir = out_root / dataset / task_id
    task = ProcessingTask(
        task_id=task_id,
        task_objective=load_task_text(task_dir),
        input_paths=raw_inputs(task_dir),
        output_dir=run_dir,
        score_rule=str(load_task_meta(task_dir).get("score_rule") or ""),
    )
    started = time.time()
    result = ProcessingClaudeSDKEntry(config).run_task(task)
    output_files = selected_output_files(result)
    if dataset == "ritbench":
        benchmark_report = score_rit(task_dir, output_files)
    else:
        benchmark_report = score_spreadsheet(
            task_dir,
            output_files,
            spreadsheetbench_data_root=spreadsheetbench_data_root,
            spreadsheetbench_eval_path=spreadsheetbench_eval_path,
            excel_recalc=excel_recalc,
        )
    row = {
        "schema_version": "tableflow.processing.internal.benchmark_smoke.row.v1",
        "created_at": utc_now(),
        "dataset": dataset,
        "task_id": task_id,
        "model": config.model_name,
        "runtime_success": result.success,
        "selected_attempt": result.selected_attempt,
        "offline_success": bool(benchmark_report.get("success")),
        "offline_score": float(benchmark_report.get("score") or 0.0),
        "elapsed_sec": time.time() - started,
        "run_dir": str(run_dir),
        "transcript_path": result.transcript_path,
        "output_files": output_files,
        "benchmark_report": benchmark_report,
        "sdk_usage": result.sdk_usage,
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
        "runtime_success",
        "selected_attempt",
        "offline_success",
        "offline_score",
        "elapsed_sec",
        "run_dir",
        "transcript_path",
    ]
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            writer.writerow({field: row.get(field) for field in fields})


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run a small benchmark smoke through the cleaned tableflow.processing.internal route.")
    parser.add_argument("--dataset", choices=["ritbench", "spreadsheetbench"], required=True)
    parser.add_argument("--dataset-root", default="")
    parser.add_argument("--tasks", nargs="*", default=[])
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--output-root", default=str(DEFAULT_OUT_ROOT / utc_now().replace(":", "").replace("+", "Z")))
    parser.add_argument("--model", default=os.getenv("DF_PROCESSING_SDK_MODEL") or os.getenv("DF_MODEL") or "claude-sonnet-4-6-thinking")
    parser.add_argument("--base-url", default=os.getenv("DF_API_URL", ""))
    parser.add_argument("--api-key", default=os.getenv("DF_API_KEY", ""))
    parser.add_argument("--repair-rounds", type=int, default=int(os.getenv("DF_PROCESSING_SDK_REPAIR_ROUNDS", "1")))
    parser.add_argument("--max-turns", type=int, default=int(os.getenv("DF_PROCESSING_SDK_MAX_TURNS", "24")))
    parser.add_argument("--max-workers", type=int, default=1)
    parser.add_argument("--script-replay", action="store_true")
    parser.add_argument("--script-replay-library", default=os.getenv("DF_PROCESSING_SDK_SCRIPT_REPLAY_LIBRARY", ""))
    parser.add_argument(
        "--spreadsheetbench-data-root",
        default=str(DEFAULT_SB_BENCH_ROOT / "SpreadsheetBench_data" / "spreadsheetbench_verified_400"),
    )
    parser.add_argument(
        "--spreadsheetbench-eval-path",
        default=str(DEFAULT_SB_BENCH_ROOT / "SpreadsheetBench-main" / "evaluation" / "evaluation.py"),
    )
    parser.add_argument("--no-excel-recalc", action="store_true")
    return parser


def main() -> None:
    args = build_parser().parse_args()
    dataset_root = resolve_path(args.dataset_root) if args.dataset_root else (
        DEFAULT_RIT_ROOT if args.dataset == "ritbench" else DEFAULT_SHEET_ROOT
    )
    task_ids = list(args.tasks) if args.tasks else list_tasks(dataset_root, args.dataset, limit=args.limit)
    out_root = Path(args.output_root)
    config = ProcessingClaudeSDKConfig(
        model_name=args.model,
        base_url=args.base_url,
        api_key=args.api_key,
        max_turns=args.max_turns,
        repair_rounds=args.repair_rounds,
        output_root=out_root,
        script_replay_enabled=bool(args.script_replay),
        script_replay_library=resolve_path(args.script_replay_library) if args.script_replay_library else None,
    )
    rows: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.max_workers)) as pool:
        futures = [
            pool.submit(
                run_one,
                dataset=args.dataset,
                dataset_root=dataset_root,
                task_id=task_id,
                out_root=out_root,
                config=config,
                spreadsheetbench_data_root=Path(args.spreadsheetbench_data_root),
                spreadsheetbench_eval_path=Path(args.spreadsheetbench_eval_path),
                excel_recalc=not args.no_excel_recalc,
            )
            for task_id in task_ids
        ]
        for future in concurrent.futures.as_completed(futures):
            rows.append(future.result())
            row = rows[-1]
            print(
                json.dumps(
                    {
                        "dataset": row["dataset"],
                        "task_id": row["task_id"],
                        "runtime_success": row["runtime_success"],
                        "offline_success": row["offline_success"],
                        "offline_score": row["offline_score"],
                        "elapsed_sec": round(float(row["elapsed_sec"]), 2),
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )
    rows.sort(key=lambda item: str(item.get("task_id")))
    success = sum(1 for row in rows if row.get("offline_success"))
    summary = {
        "schema_version": "tableflow.processing.internal.benchmark_smoke.summary.v1",
        "created_at": utc_now(),
        "dataset": args.dataset,
        "task_count": len(rows),
        "offline_success": success,
        "offline_accuracy": success / len(rows) if rows else 0.0,
        "runtime_success": sum(1 for row in rows if row.get("runtime_success")),
        "model": config.model_name,
        "output_root": str(out_root),
        "rows": rows,
    }
    write_json(out_root / args.dataset / "summary.json", summary)
    write_csv(out_root / args.dataset / "summary.csv", rows)
    print(json.dumps({k: v for k, v in summary.items() if k != "rows"}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
