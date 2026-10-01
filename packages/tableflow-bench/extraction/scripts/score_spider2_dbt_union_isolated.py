"""Score a union of Spider2-DBT submissions with per-candidate isolation.

This keeps one malformed DuckDB artifact from blocking the rest of an offline
official-score run. It never contacts a model provider.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import multiprocessing
from pathlib import Path
from typing import Any

from extraction.spider2_dbt.score import _read_jsonl, _score_candidate_worker


def _score_one(
    root: Path, task_id: str, submission: Path, candidate: dict[str, Any], timeout_seconds: float
) -> dict[str, Any]:
    """Run one official comparison in an interruptible child process."""
    context = multiprocessing.get_context("spawn")
    receiver, sender = context.Pipe(duplex=False)
    process = context.Process(
        target=_score_candidate_worker,
        args=(str(root), str(submission), candidate, sender),
    )
    process.start()
    sender.close()
    process.join(timeout_seconds)
    if process.is_alive():
        process.terminate()
        process.join(5)
        row = {"instance_id": task_id, "score": 0, "error": f"matcher_timeout:{timeout_seconds:g}s"}
    elif receiver.poll(1):
        row = receiver.recv()
    else:
        row = {"instance_id": task_id, "score": 0, "error": f"scorer_process_exit:{process.exitcode}"}
    receiver.close()
    return row


def score_union_isolated(
    root: Path,
    submission_dirs: list[Path],
    timeout_seconds: float,
    parallelism: int,
    task_ids: set[str] | None = None,
) -> dict[str, Any]:
    latest: dict[str, tuple[Path, dict[str, Any]]] = {}
    for submission in submission_dirs:
        metadata = submission / "results_metadata.jsonl"
        if not metadata.is_file():
            continue
        for candidate in _read_jsonl(metadata):
            task_id = str(candidate.get("instance_id") or "")
            if task_id and (task_ids is None or task_id in task_ids):
                latest[task_id] = (submission, candidate)

    with ThreadPoolExecutor(max_workers=parallelism) as executor:
        rows = list(
            executor.map(
                lambda item: _score_one(root, item[0], item[1][0], item[1][1], timeout_seconds),
                latest.items(),
            )
        )

    correct = sum(int(row["score"]) for row in rows)
    return {
        "scorer": "official_eval_utils.duckdb_match_isolated",
        "submitted": len(rows),
        "correct": correct,
        "accuracy": correct / len(rows) if rows else 0.0,
        "rows": rows,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True)
    parser.add_argument("--submission-dir", action="append", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--candidate-timeout-seconds", type=float, default=45)
    parser.add_argument("--parallelism", type=int, default=4)
    parser.add_argument("--task-id", action="append", default=[])
    args = parser.parse_args()
    result = score_union_isolated(
        Path(args.root),
        [Path(value) for value in args.submission_dir],
        args.candidate_timeout_seconds,
        args.parallelism,
        set(args.task_id) if args.task_id else None,
    )
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({key: value for key, value in result.items() if key != "rows"}, ensure_ascii=False))


if __name__ == "__main__":
    main()
