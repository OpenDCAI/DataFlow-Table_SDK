"""Headless, module-only runners for DABench and T2RBench.

The runner deliberately does not invoke extraction, processing, or the system
orchestrator. Each task is sent directly to the analysis entry point (Our) or
to a CLI agent with the same table folder and question.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from .common import (
    apply_proxy_usage,
    classify_failure,
    experiment_key,
    extract_usage,
    first_text,
    hash_payload,
    load_attempt_counts,
    load_jsonl,
    load_trial_results,
    model_slug,
    resolve_path,
    run_headless_cli,
    run_valid_trial,
    table_preview_text,
    task_question,
    trial_aggregates,
    usage_metrics,
    write_jsonl,
)
from .preflight import api_config_from_env, load_dabench, load_t2rbench, stratified_t2r
from .scorer import aggregate, score_dabench, score_t2rbench


DABENCH_PROMPT = """You are answering one tabular analysis benchmark task.
Use read-only file and shell tools to inspect the complete supplied table and execute a reproducible calculation. Never calculate from the inline structural preview alone. Return STRICT JSON:
{{"answer":"...","code":"optional reproducible calculation","explanation":"short evidence-based explanation"}}
Use read-only file/table tools when needed to inspect the complete files; the inline table text is only a preview. Do not modify files, use the network, or return markdown outside the JSON.
Question: {question}
Table directory: {folder}
Table preview:
{tables}
Benchmark experiment: {experiment_key}
"""

T2R_PROMPT = """You are answering one T2RBench table-to-report task.
Inspect every complete table file (and enumerate Excel worksheets before choosing one) with read-only file and shell tools, execute reproducible calculations, and write a detailed evidence-based report that answers the question. Never calculate from the inline structural preview alone. Apply the same explicit filters to every related calculation, state units and denominators, and cover numerical findings, trends, comparisons, and practical implications supported by the data. Do not infer values from filenames or unrelated files. Return STRICT JSON only:
{{"answer":"complete report"}}
Do not modify files, use the network, or return markdown outside the JSON.
Question: {question}
Table directory: {folder}
Table preview:
{tables}
Benchmark experiment: {experiment_key}
"""

BENCHMARK_REVISIONS = {
    "dabench": "b455d578e30fee513abd79936cbdf7a6de026cb5",
    "t2rbench": "c68eff25ed64b91e17ed7a8aed8be88f3adc1562",
}


def _candidate_paths(task: dict[str, Any]) -> list[Any]:
    values: list[Any] = []
    def walk(value: Any, key: str = "") -> None:
        if any(token in key.lower() for token in ("file", "table", "csv", "path", "input", "data")):
            values.append(value)
        if isinstance(value, dict):
            for child_key, child in value.items():
                walk(child, str(child_key))
        elif isinstance(value, list):
            for child in value:
                walk(child, key)
    walk(task)
    return values


def _task_sources(root: Path, task: dict[str, Any]) -> tuple[list[Path], list[Path]]:
    candidates: list[Path] = []
    for value in _candidate_paths(task):
        path = resolve_path(root, value)
        if path and path not in candidates:
            candidates.append(path)
    sources: list[Path] = []
    seen: set[Path] = set()
    for candidate in candidates:
        if candidate.is_dir():
            paths = (path for path in sorted(candidate.rglob("*")) if path.is_file())
        elif candidate.is_file():
            paths = (candidate,)
        else:
            paths = ()
        for source in paths:
            resolved = source.resolve()
            if resolved not in seen:
                seen.add(resolved)
                sources.append(source)
    return candidates, sources


def _task_folder(root: Path, task: dict[str, Any], work_root: Path) -> Path:
    folder_name = (
        _task_id(task, "t2rbench")
        if task.get("language") in {"zh", "en"}
        else str(task.get("id", task.get("index", "task")))
    )
    folder = work_root / folder_name
    folder.mkdir(parents=True, exist_ok=True)
    _, sources = _task_sources(root, task)
    for source in sources:
        target = folder / source.name
        if target.exists():
            stem, suffix = source.stem, source.suffix
            target = folder / f"{source.parent.name}__{stem}{suffix}"
            counter = 2
            while target.exists():
                target = folder / f"{source.parent.name}__{stem}_{counter}{suffix}"
                counter += 1
        # External CLIs enforce allowed-directory boundaries and reject a
        # symlink whose target is outside the task folder.
        target.write_bytes(source.read_bytes())
    return folder


def _benchmark_question(benchmark: str, task: dict[str, Any]) -> str:
    question = task_question(task)
    if benchmark == "dabench":
        constraints = str(task.get("constraints", "")).strip()
        output_format = str(task.get("format", "")).strip()
        return "\n".join(part for part in (question, constraints, output_format) if part)
    return question


def _our(benchmark: str, task: dict[str, Any], folder: Path, model: str, output_root: Path) -> dict[str, Any]:
    from tableflow.analysis import InsightEntry

    entry = InsightEntry(
        model_name=model,
        base_savedir=str(output_root / "sdk_runs"),
        max_turns=int(os.environ.get("TABLE_ANALYSIS_MAX_TURNS", "26")),
        permission_mode="default",
    )
    started = time.perf_counter()
    result = entry.analyze_folder(str(folder), question=_benchmark_question(benchmark, task), use_meta_goal=False)
    duration_ms = int((time.perf_counter() - started) * 1000)
    meta = result.get("_meta") if isinstance(result, dict) else {}
    usage = extract_usage(meta or result)
    return {"text": first_text(result), "raw": result, "usage": usage, "duration_ms": duration_ms, "returncode": 0}


def _external(
    agent: str,
    benchmark: str,
    task: dict[str, Any],
    folder: Path,
    model: str,
    env: dict[str, str],
    experiment: str,
) -> dict[str, Any]:
    tables = []
    for path in sorted(folder.iterdir()):
        if path.name == "meta.json" or not path.is_file():
            continue
        tables.append(f"## {path.name}\n{table_preview_text(path)}")
    template = DABENCH_PROMPT if benchmark == "dabench" else T2R_PROMPT
    prompt = template.format(
        question=_benchmark_question(benchmark, task),
        folder=folder.resolve(),
        tables="\n\n".join(tables),
        experiment_key=experiment,
    )
    if agent == "claude":
        command = ["claude", "-p", "--bare", "--add-dir", str(folder.resolve()), "--append-system-prompt", "You are a benchmark answerer. Inspect complete files and run calculations with read-only tools. Follow the user prompt exactly and return only the requested content.", "--output-format", "json", "--model", model, "--permission-mode", "default", "--allowed-tools", "Read,Bash", "--disallowed-tools", "Edit", "Write", "NotebookEdit", "WebFetch", "WebSearch"]
    elif agent == "codex":
        port = env.get("CODEX_PROXY_PORT", "18765")
        command = [
            "codex", "-c", 'model_provider="table"',
            "-c", 'model_providers.table.name="table"',
            "-c", f'model_providers.table.base_url="http://127.0.0.1:{port}/v1"',
            "-c", 'model_providers.table.env_key="TABLE_API_KEY"',
            "-c", 'model_providers.table.wire_api="responses"',
            "-c", 'approval_policy="never"',
            "exec", "-C", str(folder.resolve()), "-s", "danger-full-access", "--ephemeral", "--ignore-user-config", "--skip-git-repo-check", "-m", model,
        ]
    else:
        raise ValueError(f"unsupported agent: {agent}")
    return run_headless_cli(command, prompt, env=env, timeout_s=int(os.environ.get("TABLE_BENCH_TIMEOUT_S", "900")))


def run_task(
    agent: str,
    benchmark: str,
    task: dict[str, Any],
    data_root: Path,
    output_root: Path,
    model: str,
    env: dict[str, str],
    trial_index: int,
) -> dict[str, Any]:
    task_id = _task_id(task, benchmark)
    experiment = experiment_key(benchmark, agent, model, task_id, trial_index)
    started = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="tableflow-bench-") as tmp:
        try:
            folder = _task_folder(data_root, task, Path(tmp))
            trial_root = output_root / "artifacts" / f"trial-{trial_index}"
            result = _our(benchmark, task, folder, model, trial_root) if agent == "our" else _external(agent, benchmark, task, folder, model, env, experiment)
            prediction = result.get("text", "")
            scored = score_dabench(prediction, task.get("label", {})) if benchmark == "dabench" else score_t2rbench(prediction, task)
            usage = result.get("usage", {})
            candidates, sources = _task_sources(data_root, task)
            source_bytes = sum(path.stat().st_size for path in sources if path.exists())
            row = {
                "task_id": task_id,
                "benchmark": benchmark,
                "benchmark_revision": BENCHMARK_REVISIONS[benchmark],
                "agent": agent,
                "model": model,
                "experiment_key": experiment,
                "prompt_hash": hash_payload({"question": _benchmark_question(benchmark, task), "agent": agent, "model": model}),
                "prediction": prediction,
                "duration_ms": int(result.get("duration_ms", (time.perf_counter() - started) * 1000)),
                **usage_metrics(usage, model),
                "failure_type": result.get("failure_type"),
                "stderr": result.get("stderr", ""),
                "input_candidates": len(candidates),
                "input_files": len(sources),
                "input_bytes": int(source_bytes),
                "input_status": "present" if sources else "missing",
                **scored,
            }
        except Exception as exc:  # one bad task must not abort a long run
            detail = f"{type(exc).__name__}: {exc}"
            empty_scores = {"exact_match": 0} if benchmark == "dabench" else {"nac": 0.0, "icc": 0.0, "gec": 0.0, "avg": 0.0}
            row = {
                "task_id": task_id,
                "benchmark": benchmark,
                "benchmark_revision": BENCHMARK_REVISIONS[benchmark],
                "agent": agent,
                "model": model,
                "experiment_key": experiment,
                "prompt_hash": hash_payload(task),
                "duration_ms": int((time.perf_counter() - started) * 1000),
                "input_tokens": 0,
                "output_tokens": 0,
                "cost_usd": 0.0,
                "failure_type": classify_failure(detail),
                "error": detail,
                **empty_scores,
            }
    return row


def load_tasks(benchmark: str, data_root: Path, sample_size: int | None, seed: int) -> list[dict[str, Any]]:
    if benchmark == "dabench":
        tasks = load_dabench(data_root / "DABench")
        return tasks if sample_size is None else tasks[:sample_size]
    tasks = load_t2rbench(data_root / "TeleTableBench")
    runnable = [task for task in tasks if _task_sources(data_root, task)[1]]
    return stratified_t2r(runnable, sample_size or 300, seed)


def _task_id(task: dict[str, Any], benchmark: str | None = None) -> str:
    if benchmark == "t2rbench" or task.get("language") in {"zh", "en"}:
        return f"{task.get('language', 'unknown')}-{task.get('index', task.get('id', task.get('task_id')))}"
    return str(task.get("id", task.get("task_id", task.get("index"))))


def run(args: argparse.Namespace) -> dict[str, Any]:
    api = api_config_from_env()
    model = args.model or api.model
    data_root = Path(args.data_root)
    output_root = Path(args.output_root) / args.benchmark / args.agent / model_slug(model)
    output_root.mkdir(parents=True, exist_ok=True)
    tasks = load_tasks(args.benchmark, data_root, args.sample_size, args.seed)
    write_jsonl(output_root / "sample.jsonl", tasks)
    excluded_inputs: list[dict[str, Any]] = []
    release_task_count = len(tasks)
    runnable_task_count = len(tasks)
    if args.benchmark == "t2rbench":
        release_tasks = load_t2rbench(data_root / "TeleTableBench")
        excluded_inputs = [
            {
                "task_id": _task_id(task, "t2rbench"),
                "language": task.get("language"),
                "file_path": task.get("file_path"),
                "reason": "released table path is absent",
            }
            for task in release_tasks
            if not _task_sources(data_root, task)[1]
        ]
        release_task_count = len(release_tasks)
        runnable_task_count = release_task_count - len(excluded_inputs)
        write_jsonl(output_root / "excluded_missing_inputs.jsonl", excluded_inputs)
    env = api.sdk_environment()
    env.update({"DF_MODEL": model, "TABLE_MODEL": model})
    if args.agent in {"our", "claude"}:
        claude_proxy_port = 18080 + (os.getpid() % 1000)
        claude_proxy_url = f"http://127.0.0.1:{claude_proxy_port}"
        env.update(
            {
                "ANTHROPIC_BASE_URL": claude_proxy_url,
                "TABLEFLOW_LOCAL_CLAUDE_PROXY_URL": claude_proxy_url,
                "TABLEFLOW_PROXY_OPENAI_MODEL": model,
            }
        )
    # The SDK entry point reads its Claude credentials from process env;
    # external CLIs receive the same mapping explicitly below.
    os.environ.update(env)
    if args.agent in {"our", "claude"}:
        from tableflow.core.openai_anthropic_proxy import ensure_local_proxy_running

        ensure_local_proxy_running()
    proxy = None
    proxy_usage_path = output_root / "proxy_usage.jsonl"
    results_path = output_root / "results.jsonl"
    attempts_path = output_root / "attempts.jsonl"
    if not args.resume and (results_path.exists() or attempts_path.exists()):
        raise FileExistsError(f"run output already exists; pass --resume: {output_root}")
    if args.agent == "codex":
        port = 18765 + (os.getpid() % 1000)
        env["CODEX_PROXY_PORT"] = str(port)
        env["TABLE_PROXY_USAGE_FILE"] = str(proxy_usage_path)
        env["TABLE_PROXY_ERROR_FILE"] = str(output_root / "proxy_errors.log")
        env["TABLE_PROXY_BENCHMARK"] = args.benchmark
        script = Path(__file__).resolve().parents[3] / "scripts" / "codex_responses_proxy.py"
        proxy = subprocess.Popen([sys.executable, str(script), "--port", str(port)], env={**os.environ, **env}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                    break
            except OSError:
                time.sleep(0.05)
        else:
            proxy.terminate()
            raise RuntimeError("Codex Responses proxy did not become ready")
    task_ids = {_task_id(task, args.benchmark) for task in tasks}
    rows, completed = load_trial_results(results_path, task_ids, args.trials) if args.resume else ([], set())
    attempt_counts = load_attempt_counts(attempts_path) if args.resume else {}
    work = [
        (task, trial_index)
        for task in tasks
        for trial_index in range(1, args.trials + 1)
        if (_task_id(task, args.benchmark), trial_index) not in completed
    ]

    def execute(task: dict[str, Any], trial_index: int) -> dict[str, Any] | None:
        task_id = _task_id(task, args.benchmark)
        metadata = {
            "task_id": task_id,
            "trial_index": trial_index,
            "experiment_key": experiment_key(args.benchmark, args.agent, model, task_id, trial_index),
        }
        return run_valid_trial(
            lambda: run_task(args.agent, args.benchmark, task, data_root, output_root, model, env, trial_index),
            metadata=metadata,
            attempts_path=attempts_path,
            results_path=results_path,
            initial_attempt=attempt_counts.get((task_id, trial_index), 0),
            max_api_attempts=args.max_api_attempts,
        )

    try:
        with ThreadPoolExecutor(max_workers=max(1, args.concurrency)) as pool:
            futures = [pool.submit(execute, task, trial_index) for task, trial_index in work]
            for future in as_completed(futures):
                row = future.result()
                if row is not None:
                    rows.append(row)
                print(json.dumps({
                    "task_id": row.get("task_id") if row else None,
                    "trial_index": row.get("trial_index") if row else None,
                    "failure_type": row.get("failure_type") if row else "api_retry_exhausted",
                }, ensure_ascii=False), flush=True)
    finally:
        if proxy is not None:
            proxy.terminate()
            proxy.wait(timeout=5)
    rows, _ = load_trial_results(results_path, task_ids, args.trials)
    rows.sort(key=lambda row: (str(row.get("task_id")), int(row.get("trial_index", 0) or 0)))
    usage_summary = apply_proxy_usage(rows, proxy_usage_path, model) if args.agent == "codex" else {}
    write_jsonl(results_path, rows)
    metric_names = ("accuracy", "nac", "icc", "gec", "avg", "latency_ms_mean", "latency_ms_p50", "latency_ms_p95", "cost_usd")
    trial_summaries, spreads = trial_aggregates(rows, args.trials, aggregate, metric_names)
    attempts = load_jsonl(attempts_path)
    completed_pairs = {(str(row.get("task_id")), int(row.get("trial_index", 0) or 0)) for row in rows}
    complete_tasks = sum(
        all((task_id, trial_index) in completed_pairs for trial_index in range(1, args.trials + 1))
        for task_id in task_ids
    )
    aggregate_summary = aggregate(rows)
    valid_trial_completed = int(aggregate_summary.pop("completed", 0) or 0)
    valid_trial_failed = int(aggregate_summary.pop("failed", 0) or 0)
    aggregate_summary.pop("tasks", None)
    summary = {
        "agent": args.agent,
        "benchmark": args.benchmark,
        "benchmark_revision": BENCHMARK_REVISIONS[args.benchmark],
        "model": model,
        "seed": args.seed,
        "sample_size": len(tasks),
        "release_tasks": release_task_count,
        "runnable_tasks": runnable_task_count,
        "excluded_missing_inputs": len(excluded_inputs),
        "trials": args.trials,
        "expected_valid_trials": len(tasks) * args.trials,
        "valid_trials": len(rows),
        "valid_trial_completed": valid_trial_completed,
        "valid_trial_failed": valid_trial_failed,
        "complete_tasks": complete_tasks,
        "incomplete_tasks": len(tasks) - complete_tasks,
        "tasks": len(tasks),
        "completed": complete_tasks,
        "failed": len(tasks) - complete_tasks,
        "api_failure_attempts": sum(int(bool(row.get("api_failure"))) for row in attempts),
        "concurrency": args.concurrency,
        "results": str(results_path),
        "attempts": str(attempts_path),
        "trial_summaries": trial_summaries,
        "input_status_counts": dict(Counter(row.get("input_status", "unknown") for row in rows)),
        "input_file_count": sum(int(row.get("input_files", 0) or 0) for row in rows),
        **aggregate_summary,
        **spreads,
        **usage_summary,
    }
    (output_root / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent", choices=("our", "claude", "codex"), required=True)
    parser.add_argument("--benchmark", choices=("dabench", "t2rbench"), required=True)
    parser.add_argument("--data-root", required=True, help="analysis/data/raw")
    parser.add_argument("--output-root", default="runs/analysis")
    parser.add_argument("--model", default=None)
    parser.add_argument("--sample-size", type=int, default=None)
    parser.add_argument("--seed", type=int, default=20260813)
    parser.add_argument("--concurrency", type=int, default=16)
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--max-api-attempts", type=int, default=12)
    parser.add_argument("--resume", action="store_true", help="reuse valid task/trial rows and retry only missing pairs")
    args = parser.parse_args()
    print(json.dumps(run(args), ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
