"""Run MetaGPT / DeepAnalysis / Mini-SWE-Agent on two additional models.

Matrix: {gpt-5.6-terra, deepseek-v4-flash} x {metagpt, deepanalyze, miniswe},
60 DataSpace tasks with ground truth, seed 20261007.

The two model blocks run concurrently (each block sequentially over systems,
2 tasks per run). The Claude MetaGPT rerun may be running at the same time;
this runner only owns runs/new-eval/multimodel/<model>__<system>.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

BENCH = Path(
    os.environ.get(
        "DS_BENCHMARK_ROOT",
        "/Users/kellan/Project/DataFlow-Table_SDK-data/DataSpace-Benchmark",
    )
)
BASE = ROOT / "runs" / "new-eval" / "multimodel"
STATUS = BASE / "status.json"
MODELS = ["gpt-5.6-terra", "deepseek-v4-flash"]
SYSTEMS = [
    ("metagpt", "MetaGPT"),
    ("deepanalyze", "DeepAnalysis"),
    ("miniswe", "Mini-SWE-Agent"),
]
# Same gateway-ratio basis as the earlier matrix:
# gpt-5.6-terra $75/M in, $450/M out; deepseek-v4-flash $3/M in, $9/M out.
PRICES = {
    "gpt-5.6-terra": (75.0, 450.0),
    "deepseek-v4-flash": (3.0, 9.0),
}
PYTHONS = {
    "metagpt": "/opt/homebrew/Caskroom/miniconda/base/envs/metagpt-eval/bin/python",
    "deepanalyze": "/opt/homebrew/Caskroom/miniconda/base/envs/deepanalyze-eval/bin/python",
    "miniswe": "/opt/homebrew/Caskroom/miniconda/base/envs/miniswe-eval/bin/python",
}


def load_local_key() -> None:
    if os.environ.get("DS_GATEWAY_API_KEY"):
        return
    env_file = Path.home() / ".tableflow-eval.env"
    if not env_file.is_file():
        return
    for line in env_file.read_text().splitlines():
        line = line.strip()
        if line.startswith("export DS_GATEWAY_API_KEY="):
            os.environ["DS_GATEWAY_API_KEY"] = line.split("=", 1)[1]


def status_update(rid: str, state: str, extra: dict | None = None) -> None:
    st = json.loads(STATUS.read_text()) if STATUS.is_file() else {}
    entry = {"state": state, "updated": time.strftime("%Y-%m-%d %H:%M:%S")}
    if extra:
        entry.update(extra)
    st[rid] = entry
    BASE.mkdir(parents=True, exist_ok=True)
    STATUS.write_text(json.dumps(st, ensure_ascii=False, indent=2))


def model_ready(model: str) -> bool:
    env = os.environ.copy()
    env["DS_MODEL"] = model
    proc = subprocess.run(
        [sys.executable, str(ROOT / "runs" / "scripts" / "quota_check.py")],
        capture_output=True,
        text=True,
        env=env,
    )
    print(f"[probe] {model}: {(proc.stdout or proc.stderr).strip()}", flush=True)
    return proc.returncode == 0


def run_one(model: str, system: str) -> None:
    rid = f"{model}__{system}"
    run_root = BASE / rid
    marker = run_root / f"evaluation_{system}.json"
    if marker.is_file():
        status_update(rid, "done")
        return
    if not model_ready(model):
        status_update(rid, "model_unavailable")
        raise SystemExit(f"model unavailable: {model}")

    env = os.environ.copy()
    env.update(
        {
            "DS_MODEL": model,
            "DS_TASK_TIMEOUT_SEC": "5400",
            "DS_MAX_INFRA_RETRIES": "20",
            "DS_INFRA_RETRY_BACKOFF_SEC": "30",
            "DS_BENCHMARK_ROOT": str(BENCH),
            "DS_GATEWAY_MODE": "openai",
            "DS_MINISWE_PYTHON": PYTHONS["miniswe"],
            "DS_METAGPT_PYTHON": PYTHONS["metagpt"],
            "DS_DEEPANALYZE_PYTHON": PYTHONS["deepanalyze"],
            "PYTHONPATH": str(ROOT) + os.pathsep + env.get("PYTHONPATH", ""),
        }
    )
    log_dir = BASE / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"{rid}.log"
    records = run_root / system / "records"
    n_records = len(list(records.glob("*.json"))) if records.is_dir() else 0
    status_update(rid, "running", {"records": n_records})
    print(f"[start] {rid}: {n_records} records", flush=True)
    with log_path.open("a") as log:
        if n_records < 60:
            subprocess.run(
                [
                    sys.executable, "run_eval.py", "run",
                    "--systems", system,
                    "--num-tasks", "60",
                    "--seed", "20261007",
                    "--concurrency", "2",
                    "--run-root", str(run_root),
                ],
                cwd=ROOT,
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
        subprocess.run(
            [
                sys.executable, str(ROOT / "dataspace_evaluation" / "evaluate.py"),
                "--prediction-root", str(run_root / system / "predictions"),
                "--gold-root", str(BENCH / "output"),
                "--config-root", str(BENCH / "evaluation" / "configs"),
                "--output", str(marker),
            ],
            cwd=ROOT,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
    status_update(rid, "done" if marker.is_file() else "eval_failed")
    print(f"[end] {rid} evaluated={marker.is_file()}", flush=True)


def run_model_block(model: str) -> None:
    for system, _label in SYSTEMS:
        run_one(model, system)


def usage_total(run_root: Path, system: str) -> dict:
    total = {
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
        "tasks_with_usage": 0,
    }
    records = run_root / system / "records"
    if not records.is_dir():
        return total
    for rec in records.glob("*.json"):
        try:
            data = json.loads(rec.read_text())
        except Exception:
            continue
        usage = data.get("usage") or {}
        inp = usage.get("input_tokens") or usage.get("prompt_tokens") or 0
        out = usage.get("output_tokens") or usage.get("completion_tokens") or 0
        inp = int(inp) if isinstance(inp, (int, float)) else 0
        out = int(out) if isinstance(out, (int, float)) else 0
        if out == 0:
            out = int(usage.get("completion_tokens") or 0)
        cr = int(usage.get("cache_read_input_tokens") or 0)
        cw = int(usage.get("cache_creation_input_tokens") or 0)
        if inp > 0 or out > 0 or cr > 0 or cw > 0:
            total["tasks_with_usage"] += 1
        if inp > 0:
            total["input_tokens"] += inp
        if out > 0:
            total["output_tokens"] += out
        if cr > 0:
            total["cache_read_input_tokens"] += cr
        if cw > 0:
            total["cache_creation_input_tokens"] += cw
    return total


def time_stats(run_root: Path, system: str) -> dict:
    times = []
    records = run_root / system / "records"
    if records.is_dir():
        for rec in records.glob("*.json"):
            try:
                data = json.loads(rec.read_text())
            except Exception:
                continue
            value = data.get("productive_time_sec") or data.get("wall_time_sec") or 0
            if isinstance(value, (int, float)) and value > 0:
                times.append(float(value))
    if not times:
        return {"mean": None, "p50": None, "p90": None, "max": None}
    times.sort()
    n = len(times)
    return {
        "mean": round(sum(times) / n, 1),
        "p50": round(times[int(0.5 * (n - 1))], 1),
        "p90": round(times[min(n - 1, int(0.9 * (n - 1)))], 1),
        "max": round(times[-1], 1),
    }


def summarize(model: str, system: str) -> dict:
    run_root = BASE / f"{model}__{system}"
    marker = run_root / f"evaluation_{system}.json"
    if not marker.is_file():
        return {"state": "pending"}
    ev = json.loads(marker.read_text())
    usage = usage_total(run_root, system)
    pin, pout = PRICES[model]
    cost = (
        usage["input_tokens"] / 1e6 * pin
        + usage["output_tokens"] / 1e6 * pout
    )
    return {
        "state": "done",
        "tasks": ev.get("task_count"),
        "correct": ev.get("passed_task_count"),
        "accuracy": ev.get("task_accuracy"),
        "time_sec": time_stats(run_root, system),
        "usage": usage,
        "cost_usd_estimate": round(cost, 2),
    }


def aggregate() -> None:
    report = {
        "generated": time.strftime("%Y-%m-%d %H:%M:%S"),
        "tasks": 60,
        "seed": 20261007,
        "models": MODELS,
        "systems": [label for _s, label in SYSTEMS],
        "price_basis": (
            "gateway model-ratio estimate: gpt-5.6-terra $75/M in, $450/M out; "
            "deepseek-v4-flash $3/M in, $9/M out"
        ),
        "runs": {},
    }
    for model in MODELS:
        for system, label in SYSTEMS:
            report["runs"][f"{model}__{label}"] = summarize(model, system)
    (BASE / "aggregate.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    lines = [
        "# DataSpace baselines: gpt-5.6-terra / deepseek-v4-flash",
        "",
        f"- tasks: {report['tasks']} with ground truth, seed {report['seed']}",
        "- deliverable: `prediction.csv` in the task workspace",
        f"- cost basis: {report['price_basis']}",
        "",
        "| model | system | accuracy | correct | time mean (s) | time p90 (s) | input tok | output tok | cost (USD) |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for key, row in report["runs"].items():
        model, label = key.split("__", 1)
        if row.get("state") != "done":
            lines.append(f"| {model} | {label} | pending | | | | | | |")
            continue
        t = row["time_sec"]
        u = row["usage"]
        lines.append(
            f"| {model} | {label} | {row['accuracy']:.1%} | "
            f"{row['correct']}/{row['tasks']} | {t['mean']} | {t['p90']} | "
            f"{u['input_tokens']:,} | {u['output_tokens']:,} | "
            f"${row['cost_usd_estimate']:.2f} |"
        )
    (BASE / "REPORT.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines), flush=True)


def main() -> None:
    load_local_key()
    if not os.environ.get("DS_GATEWAY_API_KEY"):
        sys.exit("DS_GATEWAY_API_KEY missing (~/.tableflow-eval.env)")
    out = subprocess.run(
        ["pgrep", "-f", "multimodel_baselines_run.py"], capture_output=True, text=True
    )
    others = [p for p in out.stdout.split() if int(p) != os.getpid()]
    if others:
        sys.exit(f"another multimodel runner is active: {others}")
    BASE.mkdir(parents=True, exist_ok=True)
    print(f"start: models={MODELS}, bench={BENCH}", flush=True)
    with ThreadPoolExecutor(max_workers=len(MODELS)) as pool:
        futures = [pool.submit(run_model_block, model) for model in MODELS]
        for future in futures:
            try:
                future.result()
            except SystemExit as exc:
                print(f"[block stopped] {exc}", flush=True)
    aggregate()
    print("MULTIMODEL ALL DONE", flush=True)


if __name__ == "__main__":
    main()
