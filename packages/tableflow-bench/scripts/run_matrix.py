"""Run the resumable 3-agent x 3-model x 4-benchmark module matrix."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any


AGENTS = ("our", "claude", "codex")
MODELS = ("claude-sonnet-5", "gpt-5.6-terra", "deepseek-v4-flash")
BENCHMARKS = ("dabench", "t2rbench", "viseval", "plotcraft")


@dataclass(frozen=True)
class Job:
    benchmark: str
    agent: str
    model: str
    command: list[str]
    log_path: str
    summary_path: str


def _version(command: list[str]) -> str:
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=15, check=False)
        return (result.stdout or result.stderr).strip().splitlines()[0]
    except (OSError, subprocess.SubprocessError, IndexError):
        return "unavailable"


def _git_value(*args: str) -> str:
    result = subprocess.run(["git", *args], capture_output=True, text=True, timeout=15, check=False)
    return result.stdout.strip() if result.returncode == 0 else "unavailable"


def _plotcraft_root(root: Path, explicit: str | None) -> Path:
    if explicit:
        return Path(explicit).resolve()
    raw = root / "visualization/data/raw"
    manifests = sorted(raw.rglob("download_manifest.json"))
    if len(manifests) == 1:
        return manifests[0].parent
    raise FileNotFoundError(
        "pass --plotcraft-data-root pointing to the PlotCraft data directory; "
        f"auto-discovery found {len(manifests)} manifests under {raw}"
    )


def _preflight(root: Path, plotcraft_root: Path) -> dict[str, Any]:
    from tableflow_bench.analysis.preflight import validate_downloads as validate_analysis
    from tableflow_bench.analysis.runner import load_tasks
    from tableflow_bench.visualization.plotcraft import load_plotcraft, stratified_sample as sample_plotcraft
    from tableflow_bench.visualization.preflight import validate_downloads as validate_visualization

    analysis = validate_analysis(root / "analysis/data")
    runnable_t2r = load_tasks("t2rbench", root / "analysis/data/raw", 300, 20260813)
    visualization = validate_visualization(root / "visualization/data")
    plotcraft = load_plotcraft(plotcraft_root, require_data=True)
    sample = sample_plotcraft(plotcraft, 300, 20260829)
    counts = {
        difficulty: sum(row.get("difficulty") == difficulty for row in plotcraft)
        for difficulty in ("simple", "middle", "hard")
    }
    if len(runnable_t2r) != 300 or len(sample) != 300 or any(counts[key] < 100 for key in counts):
        raise ValueError(
            f"insufficient runnable data: t2r={len(runnable_t2r)}, "
            f"plotcraft_sample={len(sample)}, plotcraft_by_difficulty={counts}"
        )
    return {
        "analysis_release": analysis,
        "t2rbench_sample": len(runnable_t2r),
        "visualization_release": visualization,
        "plotcraft_runnable": len(plotcraft),
        "plotcraft_by_difficulty": counts,
    }


def _jobs(args: argparse.Namespace, root: Path, plotcraft_root: Path) -> list[Job]:
    output = Path(args.output_root)
    jobs: list[Job] = []
    for benchmark in args.benchmarks:
        for model in args.models:
            for agent in args.agents:
                common = [
                    "--agent", agent,
                    "--model", model,
                    "--concurrency", str(args.task_concurrency),
                    "--trials", "3",
                    "--max-api-attempts", str(args.max_api_attempts),
                ]
                if not args.fresh:
                    common.append("--resume")
                if benchmark in {"dabench", "t2rbench"}:
                    summary = output / "analysis" / benchmark / agent / model / "summary.json"
                    command = [
                        sys.executable,
                        "-m",
                        "tableflow_bench.analysis.runner",
                        "--benchmark",
                        benchmark,
                        "--data-root",
                        str(root / "analysis/data/raw"),
                        "--output-root",
                        str(output / "analysis"),
                        *common,
                    ]
                    if benchmark == "t2rbench":
                        command.extend(("--sample-size", "300"))
                elif benchmark == "viseval":
                    summary = output / "visualization" / "viseval" / agent / model / "summary.json"
                    command = [
                        sys.executable,
                        "-m",
                        "tableflow_bench.visualization.runner",
                        "--data-root",
                        str(root / "visualization/data/raw"),
                        "--output-root",
                        str(output / "visualization"),
                        "--sample-size",
                        "300",
                        *common,
                    ]
                else:
                    summary = output / "visualization" / "plotcraft" / agent / model / "summary.json"
                    command = [
                        sys.executable,
                        "-m",
                        "tableflow_bench.visualization.plotcraft_runner",
                        "--data-root",
                        str(plotcraft_root),
                        "--output-root",
                        str(output / "visualization"),
                        "--sample-size",
                        "300",
                        "--judge-model",
                        args.judge_model,
                        *common,
                    ]
                log = output / "logs" / f"{benchmark}__{agent}__{model}.log"
                jobs.append(Job(benchmark, agent, model, command, str(log), str(summary)))
    return jobs


def _run_job(job: Job) -> dict[str, Any]:
    log_path = Path(job.log_path)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    started = time.time()
    with log_path.open("a", encoding="utf-8") as log:
        log.write(json.dumps({"event": "job_start", "time": started, "command": job.command}) + "\n")
        log.flush()
        process = subprocess.run(job.command, stdout=log, stderr=subprocess.STDOUT, text=True, check=False)
        ended = time.time()
        log.write(json.dumps({"event": "job_end", "time": ended, "returncode": process.returncode}) + "\n")
    summary_path = Path(job.summary_path)
    summary = json.loads(summary_path.read_text(encoding="utf-8")) if summary_path.is_file() else {}
    protocol_complete = bool(summary) and (
        int(summary.get("valid_trials", -1)) == int(summary.get("expected_valid_trials", -2))
        and int(summary.get("incomplete_tasks", -1)) == 0
    )
    return {
        **asdict(job),
        "started_at": started,
        "ended_at": ended,
        "returncode": process.returncode,
        "protocol_complete": protocol_complete,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", default="packages/tableflow-bench")
    parser.add_argument("--plotcraft-data-root", default=None)
    parser.add_argument("--output-root", default="runs/formal-20260829")
    parser.add_argument("--agents", nargs="+", choices=AGENTS, default=list(AGENTS))
    parser.add_argument("--models", nargs="+", choices=MODELS, default=list(MODELS))
    parser.add_argument("--benchmarks", nargs="+", choices=BENCHMARKS, default=list(BENCHMARKS))
    parser.add_argument("--judge-model", default="claude-sonnet-5")
    parser.add_argument("--task-concurrency", type=int, default=4)
    parser.add_argument("--max-jobs", type=int, default=3)
    parser.add_argument("--max-api-attempts", type=int, default=12)
    parser.add_argument("--skip-download", action="store_true")
    parser.add_argument("--fresh", action="store_true", help="reject existing job outputs instead of resuming")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    if not os.environ.get("TABLE_API_URL") or not os.environ.get("TABLE_API_KEY"):
        parser.error("TABLE_API_URL and TABLE_API_KEY must be exported")
    for executable in ("claude", "codex"):
        if not shutil.which(executable):
            parser.error(f"required headless CLI is unavailable: {executable}")
    root = Path(args.data_root).resolve()
    if not args.skip_download:
        subprocess.run(
            [sys.executable, "packages/tableflow-bench/scripts/download_benchmarks.py", "--all", "--root", str(root)],
            check=True,
        )
    plotcraft_root = _plotcraft_root(root, args.plotcraft_data_root)
    preflight = _preflight(root, plotcraft_root)
    jobs = _jobs(args, root, plotcraft_root)
    output_root = Path(args.output_root)
    output_root.mkdir(parents=True, exist_ok=True)
    manifest_path = output_root / "matrix_manifest.json"
    manifest: dict[str, Any] = {
        "protocol": "3 valid trials per task; API failures excluded and retried",
        "agents": args.agents,
        "models": args.models,
        "benchmarks": args.benchmarks,
        "task_concurrency": args.task_concurrency,
        "max_jobs": args.max_jobs,
        "claude_version": _version(["claude", "--version"]),
        "codex_version": _version(["codex", "--version"]),
        "git_commit": _git_value("rev-parse", "HEAD"),
        "git_status": _git_value("status", "--short"),
        "preflight": preflight,
        "plotcraft_data_root": str(plotcraft_root),
        "jobs": [asdict(job) for job in jobs],
        "results": [],
    }
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({key: manifest[key] for key in ("preflight", "claude_version", "codex_version")}, ensure_ascii=False), flush=True)
    if args.dry_run:
        print(json.dumps({"jobs": len(jobs), "manifest": str(manifest_path)}, ensure_ascii=False), flush=True)
        return

    results: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=max(1, args.max_jobs)) as pool:
        futures = {}
        for job in jobs:
            print(json.dumps({"event": "queued", "benchmark": job.benchmark, "agent": job.agent, "model": job.model}), flush=True)
            futures[pool.submit(_run_job, job)] = job
        for future in as_completed(futures):
            result = future.result()
            results.append(result)
            manifest["results"] = sorted(results, key=lambda row: (row["benchmark"], row["model"], row["agent"]))
            manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
            print(json.dumps({"event": "finished", **result}, ensure_ascii=False), flush=True)

    report = output_root / "benchmark_report.md"
    subprocess.run(
        [sys.executable, "packages/tableflow-bench/scripts/make_report.py", "--runs", str(output_root), "--output", str(report)],
        check=True,
    )
    failed = [row for row in results if row["returncode"] != 0 or not row["protocol_complete"]]
    print(json.dumps({"jobs": len(results), "failed_jobs": len(failed), "report": str(report)}, ensure_ascii=False), flush=True)
    raise SystemExit(1 if failed else 0)


if __name__ == "__main__":
    main()
