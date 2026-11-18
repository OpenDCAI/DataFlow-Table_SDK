"""CLI entrypoint for the DataSpace × TableFlow evaluation."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from dataspace_pipeline.config import (
    MODEL_NAME,
    REPO_ROOT,
    default_run_root,
)
from dataspace_pipeline.harness.claude_code import ClaudeCodeHarness
from dataspace_pipeline.harness.codex import CodexHarness
from dataspace_pipeline.harness.deepanalyze_harness import DeepAnalyzeHarness
from dataspace_pipeline.harness.metagpt_harness import MetaGPTHarness
from dataspace_pipeline.harness.miniswe_harness import MiniSweHarness
from dataspace_pipeline.harness.tableflow_harness import TableFlowHarness
from dataspace_pipeline.monitor import monitor_loop
from dataspace_pipeline.runner import run_system, write_system_summary
from dataspace_pipeline.task_sampling import sample_tasks

HARNESSES = {
    "ours": TableFlowHarness,
    "claude-code": ClaudeCodeHarness,
    "codex": CodexHarness,
    "metagpt": MetaGPTHarness,
    "deepanalyze": DeepAnalyzeHarness,
    "miniswe": MiniSweHarness,
}


def _benchmark_root(args) -> Path:
    root = Path(
        os.environ.get("DS_BENCHMARK_ROOT")
        or args.benchmark_root
        or Path(__file__).resolve().parent / "data" / "DataSpace-Benchmark"
    )
    if not (root / "input").is_dir():
        sys.exit(f"benchmark root invalid (no input/): {root}")
    return root


def cmd_run(args) -> None:
    root = _benchmark_root(args)
    tasks = sample_tasks(root, args.num_tasks, seed=args.seed)
    public = [t for t in tasks if t.config_json is not None]
    print(f"tasks: {len(tasks)} total, {len(public)} with public reference")

    run_id = args.run_id or time.strftime("run-%Y%m%d-%H%M%S")
    run_root = Path(args.run_root) if args.run_root else default_run_root() / run_id
    run_root.mkdir(parents=True, exist_ok=True)
    (run_root / "task_list.json").write_text(
        json.dumps([t.task_id for t in tasks]), encoding="utf-8"
    )
    print(f"run root: {run_root}")

    for system in args.systems.split(","):
        system = system.strip()
        harness = HARNESSES[system]()
        print(f"=== running system: {system} (model={MODEL_NAME}) ===", flush=True)
        results = run_system(harness, tasks, run_root, concurrency=args.concurrency)
        summary = write_system_summary(run_root, system, results)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    print("all systems done")


def cmd_report(args) -> None:
    run_root = Path(args.run_root)
    root = _benchmark_root(args)
    evaluator = (
        Path(__file__).resolve().parent
        / "dataspace_evaluation" / "evaluate.py"
    )
    report = {"run_root": str(run_root), "model": MODEL_NAME, "systems": {}}
    for system_dir in sorted(p for p in run_root.iterdir() if p.is_dir()):
        system = system_dir.name
        pred_root = system_dir / "predictions"
        if not pred_root.is_dir():
            continue
        out = run_root / f"evaluation_{system}.json"
        proc = subprocess.run(
            [
                sys.executable, str(evaluator),
                "--prediction-root", str(pred_root),
                "--gold-root", str(root / "output"),
                "--config-root", str(root / "evaluation" / "configs"),
                "--output", str(out),
            ],
            capture_output=True,
            text=True,
        )
        summary_path = system_dir / "summary.json"
        summary = (
            json.loads(summary_path.read_text(encoding="utf-8"))
            if summary_path.is_file()
            else {}
        )
        eval_data: dict = {}
        if out.is_file():
            try:
                eval_data = json.loads(out.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                eval_data = {"evaluator_error": proc.stderr[-500:]}
        else:
            eval_data = {"evaluator_error": proc.stderr[-500:]}
        report["systems"][system] = {"summary": summary, "evaluation": eval_data}

    report_path = run_root / "report.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    # Human-readable table.
    print(f"\n=== DataSpace evaluation (model={MODEL_NAME}) ===")
    header = f"{'system':<14}{'tasks':>7}{'scored':>8}{'correct':>9}{'accuracy':>10}{'time_mean':>11}{'cost_total':>12}"
    print(header)
    for system, block in report["systems"].items():
        ev = block.get("evaluation") or {}
        total = ev.get("evaluated_tasks") or ev.get("total_tasks") or 0
        correct = ev.get("correct_tasks") or 0
        acc = ev.get("task_accuracy")
        acc_s = f"{acc:.1%}" if isinstance(acc, (int, float)) else "n/a"
        s = block.get("summary") or {}
        t = (s.get("time_sec") or {}).get("productive_mean", "n/a")
        c = (s.get("cost_usd") or {}).get("total", "n/a")
        n = (s.get("tasks") or 0)
        print(f"{system:<14}{n:>7}{total:>8}{correct:>9}{acc_s:>10}{str(t):>11}{str(c):>12}")
    print(f"\nfull report: {report_path}")


def cmd_smoke(args) -> None:
    """One task per system, small timeout, to validate the whole chain."""
    args.num_tasks = 1
    args.run_id = "smoke"
    args.systems = args.systems or "ours,claude-code,codex"
    args.concurrency = 1
    cmd_run(args)


def cmd_watch(args) -> None:
    run_root = Path(args.run_root)
    task_list = run_root / "task_list.json"
    total = len(json.loads(task_list.read_text())) if task_list.is_file() else args.num_tasks
    totals = {}
    for system in (args.systems.split(",") if args.systems else ["ours", "claude-code", "codex"]):
        s = system.strip()
        if (run_root / s).is_dir():
            totals[s] = total
    monitor_loop(run_root, totals, interval_sec=args.interval)


def main() -> None:
    parser = argparse.ArgumentParser(prog="run_eval")
    sub = parser.add_subparsers(dest="cmd", required=True)

    def common(p):
        p.add_argument("--benchmark-root", default=None)
        p.add_argument("--num-tasks", type=int, default=100)
        p.add_argument("--seed", type=int, default=20261007)
        p.add_argument("--systems", default="ours,claude-code,codex")
        p.add_argument("--concurrency", type=int, default=None)
        p.add_argument("--run-root", default=None)
        p.add_argument("--run-id", default=None)

    p_run = sub.add_parser("run")
    common(p_run)
    p_run.set_defaults(func=cmd_run)

    p_smoke = sub.add_parser("smoke")
    common(p_smoke)
    p_smoke.set_defaults(func=cmd_smoke)

    p_report = sub.add_parser("report")
    p_report.add_argument("--run-root", required=True)
    p_report.add_argument("--benchmark-root", default=None)
    p_report.set_defaults(func=cmd_report)

    p_watch = sub.add_parser("watch")
    p_watch.add_argument("--run-root", required=True)
    p_watch.add_argument("--systems", default=None)
    p_watch.add_argument("--num-tasks", type=int, default=100)
    p_watch.add_argument("--interval", type=int, default=300)
    p_watch.set_defaults(func=cmd_watch)

    args = parser.parse_args()
    if getattr(args, "concurrency", None) is None:
        args.concurrency = 4
    args.func(args)


if __name__ == "__main__":
    main()
