"""Seed a retry run with successful, bounded records from an earlier run."""

from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path
from typing import Any


BACKENDS = ("our", "claude-code", "codex")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", required=True)
    parser.add_argument("--destination", required=True)
    parser.add_argument("--run-label", required=True)
    parser.add_argument("--model", default="deepseek-v4-flash")
    parser.add_argument("--max-elapsed-seconds", type=float, default=300.0)
    args = parser.parse_args()

    source = Path(args.source).resolve()
    destination = Path(args.destination).resolve()
    if not source.is_dir():
        raise SystemExit(f"Source result directory does not exist: {source}")
    result_root = destination / args.model / "replicate-01"
    result_root.mkdir(parents=True, exist_ok=True)

    selected: dict[tuple[str, str], tuple[dict[str, Any], Path, Path]] = {}
    for result_file in source.rglob("*.jsonl"):
        if result_file.name not in {f"{backend}.jsonl" for backend in BACKENDS}:
            continue
        for raw in result_file.read_text(encoding="utf-8-sig", errors="replace").splitlines():
            try:
                record = json.loads(raw)
            except json.JSONDecodeError:
                continue
            backend = str(record.get("backend") or "")
            task_id = str(record.get("task_id") or "")
            answer = str(record.get("answer_or_path") or "")
            elapsed = float(record.get("elapsed_seconds") or 0)
            if (
                backend not in BACKENDS
                or record.get("model") != args.model
                or not task_id
                or record.get("error_class") is not None
                or not answer
                or elapsed > args.max_elapsed_seconds
            ):
                continue
            artifact = result_file.parent / f"{backend}_submission" / task_id / answer
            if not artifact.is_file():
                continue
            key = (backend, task_id)
            current = selected.get(key)
            if current is None or elapsed < float(current[0].get("elapsed_seconds") or 0):
                selected[key] = (record, artifact, result_file)

    counts = {backend: 0 for backend in BACKENDS}
    for backend in BACKENDS:
        run_id = f"{args.run_label}_{args.model}_replicate-01_{backend}"
        output = result_root / f"{backend}.jsonl"
        submission = result_root / f"{backend}_submission"
        if output.exists() or submission.exists():
            raise SystemExit(f"Retry destination is not empty for {backend}: {result_root}")
        metadata_rows: list[dict[str, str]] = []
        with output.open("w", encoding="utf-8") as handle:
            for (record_backend, task_id), (record, artifact, result_file) in sorted(selected.items()):
                if record_backend != backend:
                    continue
                answer = str(record["answer_or_path"])
                target = submission / task_id / answer
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(artifact, target)
                reused = dict(record)
                original_run_id = reused.get("run_id")
                reused["run_id"] = run_id
                reused["metadata"] = {
                    **dict(reused.get("metadata") or {}),
                    "reused_prior_success": True,
                    "reused_from_run_id": original_run_id,
                    "reused_from_result": str(result_file),
                    "retry_step_limit": 20,
                }
                handle.write(json.dumps(reused, ensure_ascii=False) + "\n")
                metadata_rows.append({
                    "instance_id": task_id,
                    "answer_or_path": answer,
                    "answer_type": str(record.get("answer_type") or "file"),
                })
                counts[backend] += 1
        metadata_path = submission / "results_metadata.jsonl"
        metadata_path.parent.mkdir(parents=True, exist_ok=True)
        with metadata_path.open("w", encoding="utf-8") as handle:
            for row in metadata_rows:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")

    summary = {
        "source": str(source),
        "destination": str(destination),
        "model": args.model,
        "max_elapsed_seconds": args.max_elapsed_seconds,
        "reused_successes": counts,
        "reused_total": sum(counts.values()),
    }
    (destination / "reused_successes.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    main()
