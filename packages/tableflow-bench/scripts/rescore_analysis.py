"""Rescore saved analysis generations into a new directory without API calls."""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from pathlib import Path

from tableflow_bench.analysis.common import is_api_failure, trial_aggregates, write_jsonl
from tableflow_bench.analysis.evaluation import (
    EVALUATION_PROTOCOL, REPORT_SERIALIZER, report_text, score_outcome, sdk_failure_type,
)
from tableflow_bench.analysis.scorer import SCORING_VERSION, aggregate


def read_rows(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def rescore_job(source: Path, target: Path) -> dict:
    sample_path, rows_path = source / "sample.jsonl", source / "results.jsonl"
    provenance = {"results_sha256": digest(rows_path), "sample_sha256": digest(sample_path)}
    tasks = read_rows(sample_path)
    original = read_rows(rows_path)
    if not original:
        raise ValueError(f"empty results: {source}")
    benchmark = source.parents[1].name
    task_map = {
        (f"{t['language']}-{t['index']}" if benchmark == "t2rbench" else str(t['id'])): t
        for t in tasks
    }
    if len(task_map) != len(tasks):
        raise ValueError(f"duplicate sample task IDs: {source}")
    seen, valid, excluded = set(), [], []
    for old in original:
        key = (str(old["task_id"]), int(old["trial_index"]))
        if key in seen or key[0] not in task_map or key[1] not in {1, 2, 3}:
            raise ValueError(f"invalid task/trial pair {key}: {source}")
        seen.add(key)
        task = task_map[key[0]]
        text = old.get("prediction", "")
        failure = old.get("failure_type")
        serializer = "answer-v1"
        raw_hash = None
        module_status = None
        if old["agent"] == "our":
            if Path(key[0]).name != key[0]:
                raise ValueError(f"invalid task ID: {key[0]}")
            raw_path = source / "artifacts" / f"trial-{key[1]}" / "sdk_runs" / key[0] / "result.json"
            raw_bytes = raw_path.read_bytes()
            raw_hash = hashlib.sha256(raw_bytes).hexdigest()
            raw = json.loads(raw_bytes)
            module_status = raw.get("status")
            failure = failure or sdk_failure_type(raw)
            if benchmark == "t2rbench":
                text, serializer = report_text(raw), REPORT_SERIALIZER
        row = {
            **old,
            "historical_scores": {k: old.get(k) for k in ("exact_match", "nac", "icc", "gec", "avg", "failure_type")},
            "prediction": text, "failure_type": failure,
            "module_status": module_status, "output_serializer": serializer,
            "raw_result_sha256": raw_hash,
            **score_outcome(benchmark, text, task, failure),
        }
        row["valid_trial"] = old.get("valid_trial") is not False and not is_api_failure(row)
        (valid if row["valid_trial"] else excluded).append(row)
    if provenance != {"results_sha256": digest(rows_path), "sample_sha256": digest(sample_path)}:
        raise RuntimeError(f"source changed during rescore: {source}")
    target.mkdir(parents=True, exist_ok=False)
    write_jsonl(target / "sample.jsonl", tasks)
    write_jsonl(target / "results.jsonl", valid)
    write_jsonl(target / "excluded.jsonl", excluded)
    metrics = ("accuracy", "answer_accuracy", "nac", "icc", "gec", "avg")
    rounds, spread = trial_aggregates(valid, 3, aggregate, metrics)
    pairs = {(r["task_id"], r["trial_index"]) for r in valid}
    summary = {
        **aggregate(valid), **spread,
        "benchmark": benchmark, "agent": original[0]["agent"], "model": original[0]["model"],
        "scoring_version": SCORING_VERSION, "evaluation_protocol": EVALUATION_PROTOCOL,
        "kind": "offline_rescore_not_new_generation",
        "source": str(source.resolve()), **provenance,
        "sample_size": len(tasks), "trials": 3,
        "valid_trials": len(valid), "excluded_trials": len(excluded),
        "expected_valid_trials": len(tasks) * 3,
        "complete_tasks": sum(all((task_id, t) in pairs for t in (1, 2, 3)) for task_id in task_map),
        "trial_summaries": rounds,
        "module_status_counts": dict(Counter(r.get("module_status") or "not_recorded" for r in valid)),
        "extraction_methods": dict(Counter(r.get("extraction_method") for r in valid if "extraction_method" in r)),
        "fully_extracted_trials": sum(
            r.get("score_status") == "scored" and not r.get("missing_answers")
            and not r.get("malformed_answer") and not r.get("conflicting_answers")
            for r in valid
        ) if benchmark == "dabench" else None,
        "new_api_cost_usd": 0,
        "cost_note": "Inherited recorded costs, not an invoice or new spend; incomplete/aborted usage may be absent.",
    }
    (target / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    source, output = args.runs.resolve(), args.output.resolve()
    if output == source or source in output.parents or output.exists():
        parser.error("--output must be a new directory outside --runs")
    jobs = sorted((source / "analysis").glob("*/*/*/results.jsonl"))
    if not jobs:
        parser.error("no analysis results found")
    output.mkdir(parents=True)
    summaries = []
    for job in jobs:
        summary = rescore_job(job.parent, output / job.parent.relative_to(source))
        summaries.append(summary)
        print(json.dumps({k: summary[k] for k in ("benchmark", "agent", "model", "valid_trials", "complete_tasks")}), flush=True)
    lines = [
        "# Analysis Offline Rescore V2", "",
        "No new generations or API calls. Historical results are unchanged.", "",
        "DABench uses deterministic named fields (or a bare value for one-field labels).",
        "Prose requiring interpretation is not guessed. This is a versioned local scorer, not a claim of official leaderboard equivalence.",
        "Ambiguous repeated gold fields are retained as unscorable and excluded from the score denominator for every agent; see Scorable Trials.",
        "T2R scores remain local coverage/structure proxies, not factual accuracy or official NAC/ICC/GEC.",
        "SDK needs_input/parse failures count as failed valid trials unless structured API error evidence exists.", "",
        "| Benchmark | Model | Agent | Trials | Scorable Trials | Fully Extracted | Successful Outcomes | Historical Score | V2 Score | V2 Answer Mean | Round Range |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for s in summaries:
        metric = "accuracy" if s["benchmark"] == "dabench" else "avg"
        source_summary = json.loads((Path(s["source"]) / "summary.json").read_text())
        old = source_summary.get(metric, 0)
        answer_mean = f"{s['answer_accuracy']:.2%}" if s.get("answer_accuracy") is not None else "-"
        extracted = s["fully_extracted_trials"] if s["fully_extracted_trials"] is not None else "-"
        lines.append(f"| {s['benchmark']} | {s['model']} | {s['agent']} | {s['valid_trials']} | {s['scorable_trials']} | {extracted} | {s['completed']} | {old:.2%} | {s[metric]:.2%} | {answer_mean} | {s[f'{metric}_trial_range']:.2%} |")
    lines.extend(["", "A score change here is a measurement/serialization change, not evidence of improved model capability.",
                  "Codex + Terra retains the historical no-execution anomaly; it is not silently removed or rerun."])
    (output / "report.md").write_text("\n".join(lines) + "\n")
    from tableflow_bench.analysis import evaluation, scorer
    hashes = {str(p): digest(p) for p in (Path(__file__).resolve(), Path(evaluation.__file__), Path(scorer.__file__))}
    (output / "manifest.json").write_text(json.dumps({"source": str(source), "scoring_version": SCORING_VERSION, "implementation_sha256": hashes, "jobs": summaries}, ensure_ascii=False, indent=2) + "\n")


if __name__ == "__main__":
    main()
