"""
DataCrossBench CLI for the Analysis module.
Batch evaluation tool for benchmarking multi-dataset analysis performance.
"""

import argparse
import asyncio
import json
import os
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from tableagent.logger import get_logger

from tableflows.analysis.runner import AnalysisRunner, AnalysisResult

log = get_logger(__name__)


@dataclass
class BenchmarkTask:
    """A single benchmark task."""
    flag_name: str
    datasets: List[str]
    global_goal: str
    meta_info: Dict[str, Any] = field(default_factory=dict)


class DataCrossBenchRunner:
    """
    Batch runner for DataCrossBench-style evaluation.
    Supports sequential and parallel execution.
    """

    def __init__(
        self,
        results_root: str = "./benchmark_results",
        model: str = "gpt-4o",
        output_mode: str = "concise",
        max_workers: int = 1,
    ):
        self.results_root = Path(results_root)
        self.model = model
        self.output_mode = output_mode
        self.max_workers = max_workers

    def discover_tasks(self, data_root: str) -> List[BenchmarkTask]:
        """
        Discover benchmark tasks from a directory structure.
        Expected structure:
            data_root/
                flag-1/
                    meta-info.json
                    data/
                        file1.csv
                        ...
                    output/
        """
        tasks = []
        data_path = Path(data_root)

        if not data_path.exists():
            log.warning(f"Data root does not exist: {data_root}")
            return tasks

        for flag_dir in sorted(data_path.iterdir()):
            if not flag_dir.is_dir():
                continue
            if flag_dir.name.startswith("."):
                continue

            meta_file = flag_dir / "meta-info.json"
            data_dir = flag_dir / "data"
            output_dir = flag_dir / "output"

            if not meta_file.exists():
                log.warning(f"No meta-info.json in {flag_dir}")
                continue

            with open(meta_file, encoding="utf-8") as f:
                meta = json.load(f)

            # Collect data files
            datasets = []
            if data_dir.exists():
                for fp in sorted(data_dir.iterdir()):
                    if fp.suffix.lower() in [".csv", ".json", ".jsonl", ".xlsx", ".xls"]:
                        datasets.append(str(fp))

            if not datasets:
                log.warning(f"No data files in {data_dir}")
                continue

            task = BenchmarkTask(
                flag_name=flag_dir.name,
                datasets=datasets,
                global_goal=meta.get("goal", meta.get("description", "")),
                meta_info=meta,
            )
            tasks.append(task)

        return tasks

    async def run_task(self, task: BenchmarkTask) -> Dict[str, Any]:
        """Run a single benchmark task."""
        flag_results_dir = self.results_root / task.flag_name
        flag_results_dir.mkdir(parents=True, exist_ok=True)

        log.info(f"Running task: {task.flag_name} ({len(task.datasets)} datasets)")

        runner = AnalysisRunner()
        start_time = time.time()

        try:
            result = await runner.run(
                datasets=task.datasets,
                global_goal=task.global_goal,
                output_mode=self.output_mode,
            )

            elapsed = time.time() - start_time

            task_result = {
                "flag_name": task.flag_name,
                "success": result.success,
                "pred_insights": result.pred_insights,
                "pred_summary": result.pred_summary,
                "execution_time": elapsed,
                "n_single_insights": len(result.raw_single_insights),
                "n_crossover_insights": len(result.raw_crossover_insights),
                "datasets": task.datasets,
                "global_goal": task.global_goal,
                "trajectory_path": result.trajectory_path,
            }

        except Exception as e:
            elapsed = time.time() - start_time
            log.error(f"Task {task.flag_name} failed: {e}")
            task_result = {
                "flag_name": task.flag_name,
                "success": False,
                "error": str(e),
                "execution_time": elapsed,
                "datasets": task.datasets,
                "global_goal": task.global_goal,
            }

        # Save result
        result_file = flag_results_dir / f"{task.flag_name}_result.json"
        with open(result_file, "w", encoding="utf-8") as f:
            json.dump(task_result, f, ensure_ascii=False, indent=2, default=str)

        log.info(f"  Result: success={task_result['success']}, time={elapsed:.1f}s")

        return task_result

    async def run_all(
        self,
        tasks: List[BenchmarkTask],
        run_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Run all tasks sequentially or in parallel."""
        run_id = run_id or datetime.now().strftime("%Y%m%d_%H%M%S")
        results = []

        if self.max_workers > 1:
            import concurrent.futures
            semaphore = asyncio.Semaphore(self.max_workers)

            async def run_with_semaphore(task):
                async with semaphore:
                    return await self.run_task(task)

            results = await asyncio.gather(
                *[run_with_semaphore(t) for t in tasks]
            )
        else:
            for task in tasks:
                result = await self.run_task(task)
                results.append(result)

        # Save batch summary
        summary = {
            "run_id": run_id,
            "timestamp": datetime.now().isoformat(),
            "model": self.model,
            "output_mode": self.output_mode,
            "n_tasks": len(tasks),
            "n_succeeded": sum(1 for r in results if r.get("success")),
            "total_execution_time": sum(r.get("execution_time", 0) for r in results),
            "results": results,
        }

        summary_file = self.results_root / f"batch_summary_{run_id}.json"
        with open(summary_file, "w", encoding="utf-8") as f:
            json.dump(summary, f, ensure_ascii=False, indent=2, default=str)

        log.info(f"\nBatch summary saved to {summary_file}")
        log.info(f"  Succeeded: {summary['n_succeeded']}/{summary['n_tasks']}")

        return results


# =============================================================================
# CLI
# =============================================================================


def main():
    parser = argparse.ArgumentParser(
        description="DataCrossBench evaluation CLI for Analysis module"
    )
    parser.add_argument(
        "--data-root",
        type=str,
        default="./data",
        help="Root directory containing benchmark tasks",
    )
    parser.add_argument(
        "--results-root",
        type=str,
        default="./benchmark_results",
        help="Root directory for results",
    )
    parser.add_argument(
        "--model",
        type=str,
        default="gpt-4o",
        help="LLM model to use",
    )
    parser.add_argument(
        "--output-mode",
        type=str,
        default="concise",
        choices=["concise", "detailed"],
        help="Output mode",
    )
    parser.add_argument(
        "--max-workers",
        type=int,
        default=1,
        help="Max parallel workers (default: 1, sequential)",
    )
    parser.add_argument(
        "--task",
        type=str,
        help="Run a single task by flag name",
    )
    parser.add_argument(
        "--tasks",
        type=str,
        nargs="+",
        help="Run specific tasks by flag names",
    )
    parser.add_argument(
        "--task-range",
        type=str,
        help="Run tasks in range, e.g., '1-10'",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Run all discovered tasks",
    )

    args = parser.parse_args()

    runner = DataCrossBenchRunner(
        results_root=args.results_root,
        model=args.model,
        output_mode=args.output_mode,
        max_workers=args.max_workers,
    )

    tasks = runner.discover_tasks(args.data_root)
    log.info(f"Discovered {len(tasks)} benchmark tasks")

    if args.task:
        tasks = [t for t in tasks if t.flag_name == args.task]
    elif args.tasks:
        tasks = [t for t in tasks if t.flag_name in args.tasks]
    elif args.task_range:
        # Parse range like "1-10"
        parts = args.task_range.split("-")
        if len(parts) == 2:
            start, end = int(parts[0]), int(parts[1])
            tasks = tasks[start - 1 : end]
    elif not args.all:
        log.error("Please specify --task, --tasks, --task-range, or --all")
        sys.exit(1)

    if not tasks:
        log.error("No tasks to run")
        sys.exit(1)

    log.info(f"Running {len(tasks)} task(s)")

    run_id = datetime.now().strftime("%Y%m%d_%H%M%S")
    asyncio.run(runner.run_all(tasks, run_id=run_id))


if __name__ == "__main__":
    main()
