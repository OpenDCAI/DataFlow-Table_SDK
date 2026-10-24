"""Task sampling: pick N tasks for the comparison.

Strategy: the release publishes gold answers + frozen configs for 60
representative tasks; the remaining 350 inputs are public but their references
are withheld. A 100-task run therefore takes all 60 public-reference tasks
(scoring is possible) plus 40 deterministic random tasks from the rest
(recorded for completeness; their accuracy is not locally computable).
"""

from __future__ import annotations

import json
import random
from pathlib import Path

from .config import TaskPaths


def discover_tasks(benchmark_root: Path) -> list[TaskPaths]:
    input_root = benchmark_root / "input"
    gold_root = benchmark_root / "output"
    config_root = benchmark_root / "evaluation" / "configs"
    tasks: list[TaskPaths] = []
    for task_dir in sorted(input_root.iterdir()):
        if not task_dir.is_dir() or not (task_dir / "task.json").is_file():
            continue
        task_id = task_dir.name
        gold = gold_root / task_id / "gold.csv"
        cfg = config_root / f"{task_id}.json"
        tasks.append(
            TaskPaths(
                task_id=task_id,
                task_dir=task_dir,
                context_dir=task_dir / "context",
                gold_csv=gold if gold.is_file() else None,
                config_json=cfg if cfg.is_file() else None,
            )
        )
    return tasks


def sample_tasks(benchmark_root: Path, num_tasks: int, seed: int = 20261007) -> list[TaskPaths]:
    tasks = discover_tasks(benchmark_root)
    public = [t for t in tasks if t.gold_csv is not None and t.config_json is not None]
    private = [t for t in tasks if t not in public]
    if num_tasks <= len(public):
        # Deterministic prefix keeps smoke tests stable.
        return sorted(public, key=lambda t: t.task_id)[:num_tasks]
    rng = random.Random(seed)
    extra = rng.sample(private, min(num_tasks - len(public), len(private)))
    chosen = public + sorted(extra, key=lambda t: t.task_id)
    return sorted(chosen, key=lambda t: t.task_id)


def build_task_prompt(task: TaskPaths) -> str:
    """The instruction every harness receives (identical wording for fairness)."""
    payload = json.loads((task.task_dir / "task.json").read_text(encoding="utf-8"))
    question = payload.get("question") or payload.get("task") or ""
    parts = [
        "You are a data analyst. Answer the question below by analyzing the files",
        "in the current working directory (the task workspace).",
        "",
        f"Question: {question}",
        "",
        "Deliverable: write the complete answer as a rectangular UTF-8 CSV file",
        "named `prediction.csv` in the current working directory. The first row",
        "must be a header naming each column. Column names and their order are",
        "not scored; values are compared semantically (numbers with tolerance,",
        "dates, booleans, text). Include ALL result rows, not a sample.",
        "A header-only CSV is valid if the true answer is an empty relation.",
        "",
        "Rules:",
        "- Work only with the local files provided.",
        "- Do not access the network.",
        "- Write the file yourself (do not ask anyone else to).",
    ]
    return "\n".join(parts)
