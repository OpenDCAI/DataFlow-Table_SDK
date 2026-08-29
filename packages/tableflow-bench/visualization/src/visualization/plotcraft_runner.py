"""Headless, visualization-module-only runner for PlotCraft single-turn tasks."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from tableflow_bench.analysis.common import (
    apply_proxy_usage,
    classify_failure,
    experiment_key,
    hash_payload,
    load_attempt_counts,
    load_jsonl,
    load_trial_results,
    model_slug,
    run_headless_cli,
    run_valid_trial,
    trial_aggregates,
    usage_metrics,
    write_jsonl,
)
from tableflow_bench.analysis.preflight import api_config_from_env

from .plotcraft import (
    aggregate,
    calculate_scores,
    empty_evaluation,
    execute_plot_code,
    extract_python_code,
    generation_prompt,
    judge_plot,
    load_plotcraft,
    materialize_task,
    stratified_sample,
)


BENCHMARK_REVISION = "33bc6aabd7791ad7b32f7e92104f11f2359ba890"
_OUR_PROXY_LOCK = threading.Lock()


def _prompt(name: str) -> str:
    return (Path(__file__).resolve().parents[2] / "prompts" / name).read_text(encoding="utf-8").rstrip("\n")


def _trace_usage(traces: list[dict[str, Any]]) -> dict[str, int]:
    return {
        "input_tokens": sum(int(trace.get("input_tokens", 0) or 0) for trace in traces),
        "output_tokens": sum(int(trace.get("output_tokens", 0) or 0) for trace in traces),
    }


def _trace_failure(traces: list[dict[str, Any]]) -> str | None:
    failed = [trace for trace in traces if int(trace.get("status", 0) or 0) == 0 or int(trace.get("status", 0) or 0) >= 400]
    if not failed:
        return None
    if any(int(trace.get("status", 0) or 0) == 0 for trace in failed):
        return "api_connection"
    return classify_failure(json.dumps(failed, ensure_ascii=False))


def _our_generate(
    task: dict[str, Any],
    paths: list[Path],
    artifact_dir: Path,
    model: str,
    experiment: str,
) -> dict[str, Any]:
    from tableflow.core.openai_anthropic_proxy import drain_request_trace, reset_request_trace
    from tableflow.visualization import build_preview, recommend_charts, render_chart
    from tableflow.visualization.conversation import plan_chart_with_llm

    if not paths:
        return {"failure_type": "input_missing", "usage": {}, "plan_generated": False}
    source = paths[0]
    preview = build_preview(source)
    recommendations = recommend_charts(source)
    request = f"{task.get('instruction', '')}\n\nBenchmark experiment: {experiment}"
    with _OUR_PROXY_LOCK:
        reset_request_trace()
        plan = asyncio.run(plan_chart_with_llm(request, preview, recommendations, model_name=model))
        traces = drain_request_trace()
    api_failure = _trace_failure(traces)
    if api_failure:
        return {"failure_type": api_failure, "usage": _trace_usage(traces), "plan_generated": False}
    selected = plan or (recommendations[0] if recommendations else {})
    chart_type = str(selected.get("chart_type") or "bar")
    chart_type = {
        "horizontal_bar": "bar",
        "area": "line",
        "bubble": "scatter",
    }.get(chart_type, chart_type)
    if chart_type not in {"bar", "line", "scatter", "histogram"}:
        fallback = next(
            (item for item in recommendations if item.get("chart_type") in {"bar", "line", "scatter", "histogram"}),
            {"chart_type": "bar"},
        )
        selected = {**fallback, "title": selected.get("title") or fallback.get("title")}
        chart_type = str(selected.get("chart_type") or "bar")
    artifact = render_chart(
        source,
        artifact_dir,
        chart_type=chart_type,
        x=selected.get("x"),
        y=selected.get("y"),
        title=selected.get("title"),
        limit=int(selected.get("limit", 20) or 20),
    )
    (artifact_dir / "plan.json").write_text(json.dumps(plan or {}, ensure_ascii=False, indent=2), encoding="utf-8")
    return {
        "failure_type": None if plan is not None else "tool_error",
        "usage": _trace_usage(traces),
        "plan_generated": plan is not None,
        "code_generated": False,
        "execution_success": True,
        "plot_generated": bool(artifact.get("image_path")),
        "image_path": artifact.get("image_path"),
        "artifact": artifact,
    }


def _external_generate(
    agent: str,
    task: dict[str, Any],
    task_dir: Path,
    paths: list[Path],
    artifact_dir: Path,
    model: str,
    env: dict[str, str],
    experiment: str,
) -> dict[str, Any]:
    if agent == "claude":
        command = [
            "claude",
            "-p",
            "--bare",
            "--add-dir",
            str(task_dir.resolve()),
            "--append-system-prompt",
            _prompt("plotcraft_generate.txt"),
            "--output-format",
            "json",
            "--model",
            model,
            "--permission-mode",
            "default",
            "--allowed-tools",
            "Read,Bash",
            "--disallowed-tools",
            "Edit",
            "Write",
            "NotebookEdit",
            "WebFetch",
            "WebSearch",
        ]
    else:
        port = env.get("CODEX_PROXY_PORT", "18765")
        command = [
            "codex",
            "-c",
            'model_provider="table"',
            "-c",
            'model_providers.table.name="table"',
            "-c",
            f'model_providers.table.base_url="http://127.0.0.1:{port}/v1"',
            "-c",
            'model_providers.table.env_key="TABLE_API_KEY"',
            "-c",
            'model_providers.table.wire_api="responses"',
            "-c",
            'approval_policy="never"',
            "exec",
            "-C",
            str(task_dir.resolve()),
            "-s",
            "danger-full-access",
            "--ephemeral",
            "--ignore-user-config",
            "--skip-git-repo-check",
            "-m",
            model,
        ]
    result = run_headless_cli(
        command,
        generation_prompt(task, paths, experiment),
        env=env,
        timeout_s=int(os.environ.get("TABLE_BENCH_TIMEOUT_S", "900")),
    )
    response_text = str(result.get("text") or "")
    artifact_dir.mkdir(parents=True, exist_ok=True)
    (artifact_dir / "raw_response.txt").write_text(response_text, encoding="utf-8")
    if result.get("failure_type"):
        return {
            "failure_type": result["failure_type"],
            "usage": result.get("usage", {}),
            "generation_ms": result.get("duration_ms", 0),
            "code_generated": False,
            "plan_generated": False,
        }
    code = extract_python_code(response_text)
    if not code:
        return {
            "failure_type": "tool_error",
            "usage": result.get("usage", {}),
            "generation_ms": result.get("duration_ms", 0),
            "code_generated": False,
            "plan_generated": False,
        }
    executed = execute_plot_code(
        code,
        task_dir,
        artifact_dir,
        timeout_s=int(os.environ.get("PLOTCRAFT_EXEC_TIMEOUT_S", "120")),
    )
    return {
        "failure_type": None if executed["execution_success"] else "execution_error",
        "usage": result.get("usage", {}),
        "generation_ms": result.get("duration_ms", 0),
        "code_generated": True,
        "plan_generated": False,
        **executed,
    }


def run_task(
    agent: str,
    task: dict[str, Any],
    output_root: Path,
    model: str,
    judge_model: str,
    env: dict[str, str],
    api_url: str,
    api_key: str,
    trial_index: int,
) -> dict[str, Any]:
    task_id = str(task["task_id"])
    experiment = experiment_key("plotcraft", agent, model, task_id, trial_index)
    artifact_dir = output_root / "artifacts" / f"trial-{trial_index}" / task_id.replace("/", "__")
    started = time.perf_counter()
    base = {
        "task_id": task_id,
        "benchmark": "plotcraft",
        "benchmark_revision": BENCHMARK_REVISION,
        "agent": agent,
        "model": model,
        "judge_model": judge_model,
        "experiment_key": experiment,
        "difficulty": task.get("difficulty"),
        "category": task.get("category"),
        "is_multi": task.get("is_multi"),
        "prompt_hash": hash_payload({"category": task.get("category"), "instruction": task.get("instruction"), "model": model}),
    }
    try:
        with tempfile.TemporaryDirectory(prefix="tableflow-plotcraft-") as tmp:
            task_dir, paths = materialize_task(task, Path(tmp) / "task")
            generation = (
                _our_generate(task, paths, artifact_dir, model, experiment)
                if agent == "our"
                else _external_generate(agent, task, task_dir, paths, artifact_dir, model, env, experiment)
            )
            usage = generation.pop("usage", {})
            generation_usage = usage_metrics(usage, model)
            generation_cost = generation_usage["cost_usd"]
            row = {
                **base,
                **generation,
                "input_files": len(paths),
                "input_bytes": sum(path.stat().st_size for path in paths),
                **generation_usage,
                "generation_cost_usd": generation_cost,
            }
            if str(row.get("failure_type") or "").startswith("api_"):
                return {**row, **calculate_scores(None), "duration_ms": int((time.perf_counter() - started) * 1000), "cost_usd": generation_cost}
            image_path = row.get("image_path")
            if image_path:
                judged = judge_plot(
                    task,
                    image_path,
                    api_url=api_url,
                    api_key=api_key,
                    model=judge_model,
                    prompt=_prompt("plotcraft_eval.txt"),
                    timeout_s=int(os.environ.get("PLOTCRAFT_JUDGE_TIMEOUT_S", "240")),
                )
                evaluation = judged.pop("evaluation", None)
                judge_response = judged.pop("judge_response", "")
                artifact_dir.mkdir(parents=True, exist_ok=True)
                (artifact_dir / "evaluation.json").write_text(
                    json.dumps(evaluation or empty_evaluation(), ensure_ascii=False, indent=2), encoding="utf-8"
                )
                (artifact_dir / "judge_response.txt").write_text(str(judge_response), encoding="utf-8")
                judge_failure = judged.pop("failure_type", None)
                if judge_failure and judge_failure.startswith("api_"):
                    row["failure_type"] = judge_failure
                elif judge_failure and not row.get("failure_type"):
                    row["failure_type"] = judge_failure
                row.update(judged)
                row.update(calculate_scores(evaluation))
            else:
                row.update(calculate_scores(None))
                row.update({"judge_input_tokens": 0, "judge_output_tokens": 0, "judge_cost_usd": 0.0, "judge_ms": 0})
            row["cost_usd"] = generation_cost + float(row.get("judge_cost_usd", 0) or 0)
            row["duration_ms"] = int((time.perf_counter() - started) * 1000)
            return row
    except Exception as exc:
        detail = f"{type(exc).__name__}: {exc}"
        return {
            **base,
            "failure_type": classify_failure(detail),
            "error": detail,
            "duration_ms": int((time.perf_counter() - started) * 1000),
            "input_tokens": 0,
            "output_tokens": 0,
            "judge_input_tokens": 0,
            "judge_output_tokens": 0,
            "generation_cost_usd": 0.0,
            "judge_cost_usd": 0.0,
            "cost_usd": 0.0,
            "code_generated": False,
            "plan_generated": False,
            "execution_success": False,
            "plot_generated": False,
            **calculate_scores(None),
        }


def run(args: argparse.Namespace) -> dict[str, Any]:
    api = api_config_from_env()
    model = args.model or api.model
    judge_model = args.judge_model or os.environ.get("PLOTCRAFT_JUDGE_MODEL", "claude-sonnet-5")
    available = load_plotcraft(args.data_root, require_data=True)
    tasks = stratified_sample(available, args.sample_size, args.seed)
    output_root = Path(args.output_root) / "plotcraft" / args.agent / model_slug(model)
    output_root.mkdir(parents=True, exist_ok=True)
    write_jsonl(output_root / "sample.jsonl", tasks)
    env = {**api.sdk_environment(), "DF_MODEL": model, "TABLE_MODEL": model}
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
        env.update(
            {
                "CODEX_PROXY_PORT": str(port),
                "TABLE_PROXY_USAGE_FILE": str(proxy_usage_path),
                "TABLE_PROXY_ERROR_FILE": str(output_root / "proxy_errors.log"),
                "TABLE_PROXY_BENCHMARK": "plotcraft",
            }
        )
        script = Path(__file__).resolve().parents[3] / "scripts" / "codex_responses_proxy.py"
        proxy = subprocess.Popen(
            [sys.executable, str(script), "--port", str(port)],
            env={**os.environ, **env},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        for _ in range(100):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                    break
            except OSError:
                time.sleep(0.05)
        else:
            proxy.terminate()
            raise RuntimeError("Codex Responses proxy did not become ready")

    task_ids = {str(task["task_id"]) for task in tasks}
    rows, completed = load_trial_results(results_path, task_ids, args.trials) if args.resume else ([], set())
    attempt_counts = load_attempt_counts(attempts_path) if args.resume else {}
    work = [
        (task, trial_index)
        for task in tasks
        for trial_index in range(1, args.trials + 1)
        if (str(task["task_id"]), trial_index) not in completed
    ]

    def execute(task: dict[str, Any], trial_index: int) -> dict[str, Any] | None:
        task_id = str(task["task_id"])
        return run_valid_trial(
            lambda: run_task(
                args.agent,
                task,
                output_root,
                model,
                judge_model,
                env,
                api.url,
                api.key,
                trial_index,
            ),
            metadata={
                "task_id": task_id,
                "trial_index": trial_index,
                "experiment_key": experiment_key("plotcraft", args.agent, model, task_id, trial_index),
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
                print(
                    json.dumps(
                        {
                            "task_id": row.get("task_id") if row else None,
                            "trial_index": row.get("trial_index") if row else None,
                            "failure_type": row.get("failure_type") if row else "api_retry_exhausted",
                        },
                        ensure_ascii=False,
                    ),
                    flush=True,
                )
    finally:
        if proxy is not None:
            proxy.terminate()
            proxy.wait(timeout=5)

    rows, _ = load_trial_results(results_path, task_ids, args.trials)
    rows.sort(key=lambda row: (str(row.get("task_id")), int(row.get("trial_index", 0) or 0)))
    proxy_generation_summary = {}
    if args.agent == "codex":
        proxy_generation_summary = {
            f"proxy_generation_{key}": value
            for key, value in apply_proxy_usage(rows, proxy_usage_path, model).items()
        }
    if args.agent == "codex":
        for row in rows:
            row["generation_cost_usd"] = float(row.get("cost_usd", 0) or 0)
            row["cost_usd"] = row["generation_cost_usd"] + float(row.get("judge_cost_usd", 0) or 0)
    write_jsonl(results_path, rows)

    metrics = (
        "code_generation_rate",
        "execution_success_rate",
        "plot_generation_rate",
        "task_compliance_pass_rate",
        "chart_quality_avg_score",
        "plotcraft_score",
        "latency_ms_mean",
        "latency_ms_p50",
        "latency_ms_p95",
        "generation_cost_usd",
        "judge_cost_usd",
        "cost_usd",
    )
    trial_summaries, spreads = trial_aggregates(rows, args.trials, aggregate, metrics)
    attempts = load_jsonl(attempts_path)
    completed_pairs = {(str(row.get("task_id")), int(row.get("trial_index", 0) or 0)) for row in rows}
    complete_tasks = sum(
        all((task_id, trial_index) in completed_pairs for trial_index in range(1, args.trials + 1))
        for task_id in task_ids
    )
    total_summary = aggregate(rows)
    valid_trial_completed = int(total_summary.pop("completed", 0) or 0)
    valid_trial_failed = int(total_summary.pop("failed", 0) or 0)
    total_summary.pop("tasks", None)
    summary = {
        "agent": args.agent,
        "benchmark": "plotcraft",
        "benchmark_revision": BENCHMARK_REVISION,
        "model": model,
        "judge_model": judge_model,
        "seed": args.seed,
        "available_tasks": len(available),
        "sample_size": len(tasks),
        "sample_by_difficulty": dict(Counter(str(task.get("difficulty")) for task in tasks)),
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
        **total_summary,
        **spreads,
        **proxy_generation_summary,
    }
    (output_root / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent", choices=("our", "claude", "codex"), required=True)
    parser.add_argument("--data-root", required=True, help="PlotCraft release or extracted data directory")
    parser.add_argument("--output-root", default="runs/visualization")
    parser.add_argument("--model", default=None)
    parser.add_argument("--judge-model", default=None)
    parser.add_argument("--sample-size", type=int, default=300)
    parser.add_argument("--seed", type=int, default=20260829)
    parser.add_argument("--concurrency", type=int, default=8)
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--max-api-attempts", type=int, default=12)
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    print(json.dumps(run(args), ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
