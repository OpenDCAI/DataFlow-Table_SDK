"""Headless, visualization-only runners for VisEval."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from tableflow_bench.analysis.common import (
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
    run_headless_cli,
    run_valid_trial,
    table_preview_text,
    trial_aggregates,
    usage_metrics,
    write_jsonl,
)
from .materialize import materialize_task, task_question
from .preflight import load_viseval, stratified_sample
from .scorer import aggregate, score_artifact


PROMPT = """You are a data visualization agent. Inspect the table file(s) and produce one chart plan as STRICT JSON only:
{{"chart_type":"bar|horizontal_bar|line|area|scatter|bubble|histogram|box|pie|donut|heatmap|dashboard","x":"column or null","y":"column or null","title":"short title","limit":20,"reason":"short reason"}}
Use read-only file/table tools when needed to inspect complete files; the inline table text is only a preview. Use only columns present in the data. Do not modify files or return markdown.
User request: {question}
Table directory: {folder}
Table preview:
{tables}
Benchmark experiment: {experiment_key}
"""

BENCHMARK_REVISION = "e31f904bce65b029d2b5fa0edb3be786a73a5452"
_OUR_PROXY_LOCK = threading.Lock()


def _parse_plan(value: Any) -> dict[str, Any] | None:
    if isinstance(value, dict) and str(value.get("chart_type", "")).strip():
        return value
    text = first_text(value).strip()
    if not text:
        return None
    try:
        decoded = json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
        if not match:
            start, end = text.find("{"), text.rfind("}")
            candidate = text[start : end + 1] if start >= 0 and end > start else ""
        else:
            candidate = match.group(1)
        try:
            decoded = json.loads(candidate)
        except (TypeError, ValueError):
            return None
    if isinstance(decoded, dict) and str(decoded.get("chart_type", "")).strip():
        return decoded
    return None


def _question(task: dict[str, Any]) -> str:
    return task_question(task)


def _task_folder(root: Path, task: dict[str, Any], temp_root: Path) -> tuple[Path, list[Path]]:
    folder = temp_root / str(task.get("task_id", "task"))
    return materialize_task(root, task, folder)


def _ordered_files(folder: Path) -> list[Path]:
    files = [path for path in folder.iterdir() if path.is_file() and path.name != "meta.json"]
    return sorted(files, key=lambda path: (path.name != "query_result.csv", path.name.lower()))


def _our(task: dict[str, Any], files: list[Path], output_root: Path, model: str) -> tuple[dict[str, Any] | None, list[dict[str, Any]], dict[str, Any], str | None]:
    from tableflow.visualization import build_preview, recommend_charts, render_echarts_visualization
    from tableflow.visualization.conversation import plan_chart_with_llm
    from tableflow.core.openai_anthropic_proxy import drain_request_trace, reset_request_trace

    files = sorted(files, key=lambda path: (path.name != "query_result.csv", path.name.lower()))
    previews = [build_preview(path) for path in files]
    recommendations = recommend_charts(files[0]) if files else []
    traces: list[dict[str, Any]] = []
    if files:
        # The current public visualization planner returns only a chart plan.
        # Its local protocol bridge exposes token usage, so serialize just the
        # planning call to attribute usage without changing the core API.
        with _OUR_PROXY_LOCK:
            reset_request_trace()
            plan = asyncio.run(plan_chart_with_llm(_question(task), previews[0], recommendations, model_name=model))
            traces = drain_request_trace()
    else:
        plan = None
    usage = {
        "input_tokens": sum(int(trace.get("input_tokens", 0) or 0) for trace in traces),
        "output_tokens": sum(int(trace.get("output_tokens", 0) or 0) for trace in traces),
    }
    failed_traces = [trace for trace in traces if int(trace.get("status", 0) or 0) == 0 or int(trace.get("status", 0) or 0) >= 400]
    failure_type = classify_failure(json.dumps(failed_traces, ensure_ascii=False)) if failed_traces else None
    if files and plan is None and not failed_traces:
        failure_type = "tool_error"
    artifact = None
    if files and plan is not None:
        artifact = render_echarts_visualization(
            files[0],
            output_root,
            task=_question(task),
            plan=plan or (recommendations[0] if recommendations else {}),
        )
    return artifact, previews, usage, failure_type


def _external(agent: str, task: dict[str, Any], folder: Path, artifact_dir: Path, model: str, env: dict[str, str], experiment: str) -> tuple[dict[str, Any] | None, list[dict[str, Any]], dict[str, Any], str | None]:
    from tableflow.visualization import build_preview, recommend_charts, render_echarts_visualization
    files = _ordered_files(folder)
    previews = [build_preview(path) for path in files]
    if agent == "claude":
        command = ["claude", "-p", "--bare", "--add-dir", str(folder.resolve()), "--append-system-prompt", "You are a benchmark visualization planner. Inspect complete files with read-only tools and return only the requested JSON.", "--output-format", "json", "--model", model, "--permission-mode", "default", "--allowed-tools", "Read,Bash", "--disallowed-tools", "Edit", "Write", "NotebookEdit", "WebFetch", "WebSearch"]
    else:
        port = env.get("CODEX_PROXY_PORT", "18765")
        command = ["codex", "-c", 'model_provider="table"', "-c", 'model_providers.table.name="table"', "-c", f'model_providers.table.base_url="http://127.0.0.1:{port}/v1"', "-c", 'model_providers.table.env_key="TABLE_API_KEY"', "-c", 'model_providers.table.wire_api="responses"', "-c", 'approval_policy="never"', "exec", "-C", str(folder.resolve()), "-s", "danger-full-access", "--ephemeral", "--ignore-user-config", "--skip-git-repo-check", "-m", model]
    tables = []
    for path in sorted(folder.iterdir()):
        if path.name == "meta.json" or not path.is_file():
            continue
        tables.append(f"## {path.name}\n{table_preview_text(path)}")
    result = run_headless_cli(command, PROMPT.format(question=_question(task), folder=folder.resolve(), tables="\n\n".join(tables), experiment_key=experiment), env=env, timeout_s=int(os.environ.get("TABLE_BENCH_TIMEOUT_S", "900")))
    artifact_dir.mkdir(parents=True, exist_ok=True)
    (artifact_dir / "agent_output.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    plan = _parse_plan(result.get("parsed"))
    failure_type = result.get("failure_type")
    if files and plan is None and failure_type is None:
        failure_type = "tool_error"
    artifact = render_echarts_visualization(
        files[0],
        artifact_dir,
        task=_question(task),
        plan=plan,
    ) if files and plan else None
    return artifact, previews, result.get("usage", {}), failure_type


def run_task(agent: str, task: dict[str, Any], data_root: Path, output_root: Path, model: str, env: dict[str, str], trial_index: int) -> dict[str, Any]:
    task_id = str(task.get("task_id"))
    experiment = experiment_key("viseval", agent, model, task_id, trial_index)
    started = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="tableflow-viz-") as tmp:
        try:
            folder, files = _task_folder(data_root, task, Path(tmp))
            failure_type = None
            artifact_dir = output_root / "artifacts" / f"trial-{trial_index}" / task_id.replace("/", "__")
            if agent == "our":
                artifact, previews, usage, failure_type = _our(
                    task,
                    files,
                    artifact_dir,
                    model,
                )
            else:
                artifact, previews, usage, failure_type = _external(agent, task, folder, artifact_dir, model, env, experiment)
            scored = score_artifact(artifact, task, previews)
            if failure_type:
                scored = {key: 0 for key in ("validity", "legality", "readability", "vis_eval_score", "semantic_score", "chart_type_match", "x_match", "y_match")}
            return {"task_id": task_id, "benchmark": "viseval", "benchmark_revision": BENCHMARK_REVISION, "agent": agent, "model": model, "experiment_key": experiment, "prompt_hash": hash_payload({"task": task, "model": model}), "duration_ms": int((time.perf_counter() - started) * 1000), **usage_metrics(usage, model), "failure_type": failure_type, "artifact": artifact, **scored}
        except Exception as exc:
            detail = f"{type(exc).__name__}: {exc}"
            return {"task_id": task_id, "benchmark": "viseval", "benchmark_revision": BENCHMARK_REVISION, "agent": agent, "model": model, "experiment_key": experiment, "prompt_hash": hash_payload(task), "duration_ms": int((time.perf_counter() - started) * 1000), "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0, "failure_type": classify_failure(detail), "error": detail, "validity": 0, "legality": 0, "readability": 0, "vis_eval_score": 0.0, "semantic_score": 0.0, "chart_type_match": 0, "x_match": 0, "y_match": 0}


def run(args: argparse.Namespace) -> dict[str, Any]:
    from tableflow_bench.analysis.preflight import api_config_from_env
    api = api_config_from_env()
    model = args.model or api.model
    data_root = Path(args.data_root)
    tasks = stratified_sample(load_viseval(data_root / "viseval_dataset", "all"), args.sample_size, args.seed)
    output_root = Path(args.output_root) / "viseval" / args.agent / model_slug(model)
    output_root.mkdir(parents=True, exist_ok=True)
    write_jsonl(output_root / "sample.jsonl", tasks)
    env = {
        **api.sdk_environment(),
        "DF_MODEL": model,
        "TABLE_MODEL": model,
        "TABLE_BENCH_ARTIFACT_ROOT": str(output_root / "artifacts"),
    }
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
        env["TABLE_PROXY_BENCHMARK"] = "viseval"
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
    task_ids = {str(task.get("task_id")) for task in tasks}
    rows, completed = load_trial_results(results_path, task_ids, args.trials) if args.resume else ([], set())
    attempt_counts = load_attempt_counts(attempts_path) if args.resume else {}
    work = [
        (task, trial_index)
        for task in tasks
        for trial_index in range(1, args.trials + 1)
        if (str(task.get("task_id")), trial_index) not in completed
    ]

    def execute(task: dict[str, Any], trial_index: int) -> dict[str, Any] | None:
        task_id = str(task.get("task_id"))
        return run_valid_trial(
            lambda: run_task(args.agent, task, data_root, output_root, model, env, trial_index),
            metadata={
                "task_id": task_id,
                "trial_index": trial_index,
                "experiment_key": experiment_key("viseval", args.agent, model, task_id, trial_index),
            },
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
                print(json.dumps({"task_id": row.get("task_id") if row else None, "trial_index": row.get("trial_index") if row else None, "failure_type": row.get("failure_type") if row else "api_retry_exhausted"}, ensure_ascii=False), flush=True)
    finally:
        if proxy is not None:
            proxy.terminate()
            proxy.wait(timeout=5)
    rows, _ = load_trial_results(results_path, task_ids, args.trials)
    rows.sort(key=lambda row: (str(row.get("task_id")), int(row.get("trial_index", 0) or 0)))
    usage_summary = apply_proxy_usage(rows, proxy_usage_path, model) if args.agent == "codex" else {}
    write_jsonl(results_path, rows)
    metrics = ("validity", "legality", "readability", "vis_eval_score", "semantic_score", "chart_type_accuracy", "x_accuracy", "y_accuracy", "latency_ms_mean", "latency_ms_p50", "latency_ms_p95", "cost_usd")
    trial_summaries, spreads = trial_aggregates(rows, args.trials, aggregate, metrics)
    attempts = load_jsonl(attempts_path)
    completed_pairs = {(str(row.get("task_id")), int(row.get("trial_index", 0) or 0)) for row in rows}
    complete_tasks = sum(all((task_id, trial_index) in completed_pairs for trial_index in range(1, args.trials + 1)) for task_id in task_ids)
    aggregate_summary = aggregate(rows)
    valid_trial_completed = int(aggregate_summary.pop("completed", 0) or 0)
    valid_trial_failed = int(aggregate_summary.pop("failed", 0) or 0)
    aggregate_summary.pop("tasks", None)
    summary = {
        "agent": args.agent,
        "benchmark": "viseval",
        "benchmark_revision": BENCHMARK_REVISION,
        "model": model,
        "seed": args.seed,
        "sample_size": len(tasks),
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
        **aggregate_summary,
        **spreads,
        **usage_summary,
    }
    (output_root / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent", choices=("our", "claude", "codex"), required=True)
    parser.add_argument("--data-root", required=True, help="visualization/data/raw")
    parser.add_argument("--output-root", default="runs/visualization")
    parser.add_argument("--model", default=None)
    parser.add_argument("--sample-size", type=int, default=300)
    parser.add_argument("--seed", type=int, default=20260813)
    parser.add_argument("--concurrency", type=int, default=16)
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--max-api-attempts", type=int, default=12)
    parser.add_argument("--resume", action="store_true", help="reuse valid task/trial rows and retry only missing pairs")
    args = parser.parse_args()
    print(json.dumps(run(args), ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
