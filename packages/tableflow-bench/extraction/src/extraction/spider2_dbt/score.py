"""Offline Spider 2.0 DBT scoring using the official DuckDB matcher.

The upstream ``evaluate_beta.py`` imports its Google Sheets reporting client at
module import time.  That is unrelated to scoring local DBT artifacts and
prevents reproducible offline runs.  This module reads the official evaluation
metadata only inside the scorer and delegates each DuckDB comparison to the
official ``eval_utils.duckdb_match`` implementation.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import multiprocessing
import os
from pathlib import Path
from typing import Any


class _DuckDBConnectionPolicy:
    """Scope connection settings to the dynamically loaded scorer only."""

    def __init__(self, module, threads):
        self.module = module
        self.threads = threads

    def __getattr__(self, name):
        return getattr(self.module, name)

    def connect(self, *args, **kwargs):
        kwargs['config'] = {**(kwargs.get('config') or {}), 'threads': str(self.threads)}
        return self.module.connect(*args, **kwargs)


def _load_matcher(spider2_dbt_root: Path):
    module_path = spider2_dbt_root / "evaluation_suite" / "eval_utils.py"
    spec = importlib.util.spec_from_file_location("spider2_dbt_eval_utils", module_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load the official matcher: {module_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    threads = os.environ.get('SPIDER2_DBT_SCORER_THREADS')
    if threads is not None:
        if int(threads) < 1:
            raise ValueError('Scoring connection threads must be positive.')
        module.duckdb = _DuckDBConnectionPolicy(module.duckdb, int(threads))
    return module.duckdb_match


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _score_candidates(
    *,
    root: Path,
    candidates: list[tuple[Path, dict[str, Any]]],
) -> dict[str, Any]:
    gold_path = root / "evaluation_suite" / "gold" / "spider2_eval.jsonl"
    if not gold_path.is_file():
        raise FileNotFoundError("Official evaluator metadata is missing.")

    duckdb_match = _load_matcher(root)
    gold_by_id = {row["instance_id"]: row for row in _read_jsonl(gold_path)}
    rows: list[dict[str, Any]] = []
    for submission, candidate in candidates:
        task_id = str(candidate.get("instance_id") or "")
        gold = gold_by_id.get(task_id)
        score = 0
        error: str | None = None
        if gold is None:
            error = "unknown_task"
        elif candidate.get("answer_type") != "file":
            error = "unsupported_answer_type"
        else:
            evaluations = gold.get("evaluation")
            evaluations = evaluations if isinstance(evaluations, list) else [evaluations]
            if not evaluations or any(item.get("func") != "duckdb_match" for item in evaluations if isinstance(item, dict)):
                error = "unsupported_official_evaluator"
            else:
                candidate_db = submission / task_id / str(candidate.get("answer_or_path") or "")
                if not candidate_db.is_file():
                    error = "candidate_file_missing"
                else:
                    try:
                        scores = []
                        for evaluation in evaluations:
                            parameters = dict(evaluation.get("parameters") or {})
                            parameters["gold"] = str(
                                root / "evaluation_suite" / "gold" / task_id / str(parameters["gold"])
                            )
                            scores.append(int(duckdb_match(str(candidate_db), **parameters)))
                        score = max(scores, default=0)
                    except Exception as exc:  # The official matcher treats invalid candidates as zero.
                        error = f"matcher_error:{type(exc).__name__}"
        rows.append({"instance_id": task_id, "score": score, "error": error})

    completed = len(rows)
    correct = sum(row["score"] for row in rows)
    return {
        "scorer": "official_eval_utils.duckdb_match",
        "submitted": completed,
        "correct": correct,
        "accuracy": correct / completed if completed else 0.0,
        "rows": rows,
    }


def score_submission(*, spider2_dbt_root: str | Path, submission_dir: str | Path) -> dict[str, Any]:
    """Score submitted local DB files without exposing scorer metadata to agents."""

    root = Path(spider2_dbt_root).resolve()
    submission = Path(submission_dir).resolve()
    metadata_path = submission / "results_metadata.jsonl"
    if not metadata_path.is_file():
        raise FileNotFoundError("Submission metadata is missing.")
    candidates = [(submission, candidate) for candidate in _read_jsonl(metadata_path)]
    return _score_candidates(root=root, candidates=candidates)


def _score_candidate_worker(
    root: str,
    submission: str,
    candidate: dict[str, Any],
    connection: Any,
) -> None:
    try:
        result = _score_candidates(
            root=Path(root),
            candidates=[(Path(submission), candidate)],
        )
        connection.send(result["rows"][0])
    except BaseException as exc:
        connection.send(
            {
                "instance_id": str(candidate.get("instance_id") or ""),
                "score": 0,
                "error": f"scorer_process_error:{type(exc).__name__}",
            }
        )
    finally:
        connection.close()


def score_submission_isolated(
    *,
    spider2_dbt_root: str | Path,
    submission_dir: str | Path,
    candidate_timeout_seconds: float,
) -> dict[str, Any]:
    """Score candidates in separate processes so one bad DB cannot block the run."""

    if candidate_timeout_seconds <= 0:
        raise ValueError("candidate_timeout_seconds must be positive")

    root = Path(spider2_dbt_root).resolve()
    submission = Path(submission_dir).resolve()
    metadata_path = submission / "results_metadata.jsonl"
    if not metadata_path.is_file():
        raise FileNotFoundError("Submission metadata is missing.")

    context = multiprocessing.get_context("spawn")
    rows: list[dict[str, Any]] = []
    for candidate in _read_jsonl(metadata_path):
        receiver, sender = context.Pipe(duplex=False)
        process = context.Process(
            target=_score_candidate_worker,
            args=(str(root), str(submission), candidate, sender),
        )
        process.start()
        sender.close()
        process.join(candidate_timeout_seconds)
        if process.is_alive():
            process.terminate()
            process.join(5)
            row = {
                "instance_id": str(candidate.get("instance_id") or ""),
                "score": 0,
                "error": f"matcher_timeout:{candidate_timeout_seconds:g}s",
            }
        elif receiver.poll(1):
            row = receiver.recv()
        else:
            row = {
                "instance_id": str(candidate.get("instance_id") or ""),
                "score": 0,
                "error": f"scorer_process_exit:{process.exitcode}",
            }
        receiver.close()
        rows.append(row)

    completed = len(rows)
    correct = sum(int(row["score"]) for row in rows)
    return {
        "scorer": "official_eval_utils.duckdb_match_isolated",
        "submitted": completed,
        "correct": correct,
        "accuracy": correct / completed if completed else 0.0,
        "rows": rows,
    }


def score_submission_union(
    *,
    spider2_dbt_root: str | Path,
    submission_dirs: list[str | Path],
    excluded_task_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Score the latest candidate per task across canonical and live worker outputs."""

    root = Path(spider2_dbt_root).resolve()
    excluded = excluded_task_ids or set()
    latest: dict[str, tuple[Path, dict[str, Any]]] = {}
    for value in submission_dirs:
        submission = Path(value).resolve()
        metadata_path = submission / "results_metadata.jsonl"
        if not metadata_path.is_file():
            continue
        for candidate in _read_jsonl(metadata_path):
            task_id = str(candidate.get("instance_id") or "")
            if task_id and task_id not in excluded:
                latest[task_id] = (submission, candidate)
    return _score_candidates(root=root, candidates=list(latest.values()))


def main() -> None:
    parser = argparse.ArgumentParser(description="Offline scorer for Spider 2.0 DBT DuckDB submissions")
    parser.add_argument("--root", required=True, help="Official spider2-dbt repository")
    parser.add_argument("--submission-dir", action="append", required=True)
    parser.add_argument("--output")
    parser.add_argument(
        "--union",
        action="store_true",
        help="Score the latest candidate per task across every --submission-dir.",
    )
    parser.add_argument(
        "--exclude-task-metadata",
        help="Optional canonical results_metadata.jsonl whose task IDs are excluded from a union score.",
    )
    parser.add_argument(
        "--candidate-timeout-seconds",
        type=float,
        default=0,
        help="Score each candidate in an isolated process with this timeout; zero disables isolation.",
    )
    args = parser.parse_args()
    if args.union:
        excluded: set[str] = set()
        if args.exclude_task_metadata:
            metadata = Path(args.exclude_task_metadata)
            if metadata.is_file():
                excluded = {
                    str(row.get("instance_id") or "")
                    for row in _read_jsonl(metadata)
                    if row.get("instance_id")
                }
        result = score_submission_union(
            spider2_dbt_root=args.root,
            submission_dirs=args.submission_dir,
            excluded_task_ids=excluded,
        )
    elif len(args.submission_dir) != 1:
        parser.error("Multiple --submission-dir values require --union.")
    elif args.candidate_timeout_seconds > 0:
        result = score_submission_isolated(
            spider2_dbt_root=args.root,
            submission_dir=args.submission_dir[0],
            candidate_timeout_seconds=args.candidate_timeout_seconds,
        )
    else:
        result = score_submission(spider2_dbt_root=args.root, submission_dir=args.submission_dir[0])
    if args.output:
        output = Path(args.output)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({key: value for key, value in result.items() if key != "rows"}, ensure_ascii=False))


if __name__ == "__main__":
    main()
