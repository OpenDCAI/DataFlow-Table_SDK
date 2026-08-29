"""Headless, visualization-only runners for VisEval."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from tableflow_bench.analysis.common import compute_cost, extract_usage, first_text, hash_payload, resolve_path, run_headless_cli, write_jsonl
from .preflight import load_viseval, stratified_sample
from .scorer import aggregate, score_artifact


PROMPT = """You are a data visualization agent. Inspect the table file(s) and produce one chart plan as STRICT JSON only:
{{"chart_type":"bar|horizontal_bar|line|area|scatter|bubble|histogram|box|pie|donut|heatmap|dashboard","x":"column or null","y":"column or null","title":"short title","limit":20,"reason":"short reason"}}
Use read-only file/table tools when needed to inspect complete files; the inline table text is only a preview. Use only columns present in the data. Do not modify files or return markdown.
User request: {question}
Table directory: {folder}
Table preview:
{tables}
"""

BENCHMARK_REVISION = "e31f904bce65b029d2b5fa0edb3be786a73a5452"


def _question(task: dict[str, Any]) -> str:
    for key in ("query", "question", "prompt", "instruction", "task", "description"):
        value = task.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return "Create the most informative chart for this table."


def _paths(root: Path, task: dict[str, Any]) -> list[Path]:
    out: list[Path] = []
    def walk(value: Any, key: str = "") -> None:
        if isinstance(value, dict):
            for key, child in value.items():
                if any(token in str(key).lower() for token in ("file", "table", "path", "csv", "data", "database")):
                    path = resolve_path(root, child)
                    if path and path not in out:
                        out.append(path)
                walk(child, str(key))
        elif isinstance(value, list):
            for child in value:
                walk(child, key)
        elif isinstance(value, str):
            if any(token in key.lower() for token in ("file", "table", "path", "csv", "data", "database", "db_id")):
                path = resolve_path(root, value)
                if path and path not in out:
                    out.append(path)
    walk(task)
    if not out:
        for suffix in ("*.csv", "*.xlsx", "*.xls", "*.json", "*.parquet"):
            out.extend(path for path in root.rglob(suffix) if path not in out)
    return out[:8]


def _task_folder(root: Path, task: dict[str, Any], temp_root: Path) -> tuple[Path, list[Path]]:
    folder = temp_root / str(task.get("task_id", "task"))
    folder.mkdir(parents=True, exist_ok=True)
    candidates = _paths(root, task)
    sources: list[Path] = []
    for candidate in candidates:
        if candidate.is_dir():
            sources.extend(path for path in sorted(candidate.rglob("*")) if path.is_file())
        elif candidate.is_file():
            sources.append(candidate)
        if len(sources) >= 8:
            break
    linked: list[Path] = []
    for source in sources:
        target = folder / source.name
        if not target.exists():
            target.write_bytes(source.read_bytes())
        linked.append(target)
    return folder, linked


def _our(task: dict[str, Any], files: list[Path], output_root: Path, model: str) -> tuple[dict[str, Any] | None, list[dict[str, Any]], dict[str, Any]]:
    from tableflow.visualization import build_preview, recommend_charts, render_echarts_visualization
    from tableflow.visualization.conversation import plan_chart_with_llm
    previews = [build_preview(path) for path in files]
    recommendations = recommend_charts(files[0]) if files else []
    plan = asyncio.run(plan_chart_with_llm(_question(task), previews[0], recommendations, model_name=model, return_metadata=True)) if files else None
    artifact = None
    if files:
        artifact = render_echarts_visualization(files[0], output_root, task=_question(task), plan=plan or (recommendations[0] if recommendations else {}))
    return artifact, previews, extract_usage(plan or {})


def _external(agent: str, task: dict[str, Any], folder: Path, model: str, env: dict[str, str]) -> tuple[dict[str, Any] | None, list[dict[str, Any]], dict[str, Any]]:
    from tableflow.visualization import build_preview, recommend_charts, render_echarts_visualization
    files = list(folder.iterdir())
    files = [path for path in files if path.name != "meta.json" and path.is_file()]
    previews = [build_preview(path) for path in files]
    if agent == "claude":
        command = ["claude", "-p", "--bare", "--add-dir", str(folder.resolve()), "--system-prompt", "You are a benchmark visualization planner. Follow the user prompt exactly and return only the requested JSON.", "--output-format", "json", "--model", model, "--permission-mode", "default", "--disallowed-tools", "Edit", "Write", "NotebookEdit", "WebFetch", "WebSearch"]
    else:
        port = env.get("CODEX_PROXY_PORT", "18765")
        command = ["codex", "-c", 'model_provider="table"', "-c", 'model_providers.table.name="table"', "-c", f'model_providers.table.base_url="http://127.0.0.1:{port}/v1"', "-c", 'model_providers.table.env_key="TABLE_API_KEY"', "-c", 'model_providers.table.wire_api="responses"', "--add-dir", str(folder.resolve()), "-a", "never", "-s", "read-only", "-m", model, "exec"]
    tables = []
    for path in sorted(folder.iterdir()):
        if path.name == "meta.json" or not path.is_file():
            continue
        try:
            tables.append(f"## {path.name}\n{path.read_text(encoding='utf-8', errors='replace')[:12000]}")
        except OSError:
            continue
    result = run_headless_cli(command, PROMPT.format(question=_question(task), folder=folder.resolve(), tables="\n\n".join(tables)), env=env, timeout_s=int(os.environ.get("TABLE_BENCH_TIMEOUT_S", "900")))
    plan = result.get("parsed") if isinstance(result.get("parsed"), dict) else None
    if isinstance(plan, dict) and isinstance(plan.get("result"), dict):
        plan = plan["result"]
    if isinstance(plan, dict) and isinstance(plan.get("result"), str):
        try:
            decoded = json.loads(plan["result"])
            plan = decoded if isinstance(decoded, dict) else None
        except (TypeError, ValueError):
            plan = None
    if files and plan is None:
        recommendations = recommend_charts(files[0])
        plan = recommendations[0] if recommendations else None
    artifact = render_echarts_visualization(files[0], Path(os.environ.get("TABLE_BENCH_ARTIFACT_ROOT", "runs/visualization/artifacts")), task=_question(task), plan=plan) if files and plan else None
    return artifact, previews, result.get("usage", {})


def run_task(agent: str, task: dict[str, Any], data_root: Path, output_root: Path, model: str, env: dict[str, str]) -> dict[str, Any]:
    started = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="tableflow-viz-") as tmp:
        try:
            folder, files = _task_folder(data_root, task, Path(tmp))
            artifact, previews, usage = _our(task, files, output_root, model) if agent == "our" else _external(agent, task, folder, model, env)
            scored = score_artifact(artifact, task, previews)
            return {"task_id": str(task.get("task_id")), "benchmark_revision": BENCHMARK_REVISION, "agent": agent, "model": model, "prompt_hash": hash_payload({"task": task, "model": model}), "duration_ms": int((time.perf_counter() - started) * 1000), "input_tokens": int(usage.get("input_tokens", usage.get("prompt_tokens", usage.get("input", 0))) or 0), "output_tokens": int(usage.get("output_tokens", usage.get("completion_tokens", usage.get("output", 0))) or 0), "cost_usd": compute_cost(usage, model), "failure_type": None, "artifact": artifact, **scored}
        except Exception as exc:
            return {"task_id": str(task.get("task_id")), "benchmark_revision": BENCHMARK_REVISION, "agent": agent, "model": model, "prompt_hash": hash_payload(task), "duration_ms": int((time.perf_counter() - started) * 1000), "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0, "failure_type": "exception", "error": f"{type(exc).__name__}: {exc}", "validity": 0, "legality": 0, "readability": 0, "vis_eval_score": 0.0}


def _load_resume_rows(path: Path, task_ids: set[str]) -> tuple[list[dict[str, Any]], set[str]]:
    if not path.is_file():
        return [], set()
    rows: list[dict[str, Any]] = []
    completed: set[str] = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        task_id = str(row.get("task_id", ""))
        if task_id in task_ids and not row.get("failure_type"):
            rows.append(row)
            completed.add(task_id)
    return rows, completed


def run(args: argparse.Namespace) -> dict[str, Any]:
    from tableflow_bench.analysis.preflight import api_config_from_env
    api = api_config_from_env()
    model = args.model or api.model
    data_root = Path(args.data_root)
    tasks = stratified_sample(load_viseval(data_root / "viseval_dataset", "all"), args.sample_size, args.seed)
    write_jsonl(Path(args.output_root) / args.agent / "sample.jsonl", tasks)
    output_root = Path(args.output_root) / args.agent
    output_root.mkdir(parents=True, exist_ok=True)
    env = {**api.sdk_environment(), "OPENAI_API_KEY": api.key, "OPENAI_BASE_URL": api.url, "TABLE_BENCH_ARTIFACT_ROOT": str(output_root / "artifacts")}
    os.environ.update(env)
    proxy = None
    if args.agent == "codex":
        port = 18765 + (os.getpid() % 1000)
        env["CODEX_PROXY_PORT"] = str(port)
        script = Path(__file__).resolve().parents[3] / "scripts" / "codex_responses_proxy.py"
        proxy = subprocess.Popen([sys.executable, str(script), "--port", str(port)], env={**os.environ, **env}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                    break
            except OSError:
                time.sleep(0.05)
    results_path = output_root / "results.jsonl"
    task_ids = {str(task.get("task_id")) for task in tasks}
    rows, completed = _load_resume_rows(results_path, task_ids) if args.resume else ([], set())
    tasks_to_run = [task for task in tasks if str(task.get("task_id")) not in completed]
    try:
        with ThreadPoolExecutor(max_workers=max(1, args.concurrency)) as pool:
            futures = [pool.submit(run_task, args.agent, task, Path(args.data_root), output_root, model, env) for task in tasks_to_run]
            for future in as_completed(futures):
                row = future.result(); rows.append(row); print(json.dumps({"task_id": row["task_id"], "failure_type": row.get("failure_type")}, ensure_ascii=False), flush=True)
    finally:
        if proxy is not None:
            proxy.terminate()
            proxy.wait(timeout=5)
    rows.sort(key=lambda row: row["task_id"])
    write_jsonl(results_path, rows)
    summary = {"agent": args.agent, "benchmark": "viseval", "benchmark_revision": BENCHMARK_REVISION, "model": model, "seed": args.seed, "sample_size": len(tasks), "concurrency": args.concurrency, "results": str(results_path), **aggregate(rows)}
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
    parser.add_argument("--resume", action="store_true", help="reuse successful rows in an existing results.jsonl")
    args = parser.parse_args()
    print(json.dumps(run(args), ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
