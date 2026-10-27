"""9-run DataSpace matrix: 3 models x 3 systems on the 60 scorable tasks.

Order per user directive: codex and claude-code first, ours last.
Each run is a fresh subprocess of run_eval.py with DS_MODEL set (config
reads the model at import time), then offline evaluation against gold.
Resumable: a run with an existing evaluation_<system>.json is skipped.

Progress: runs/matrix/status.json, per-run logs runs/matrix/<model>__<sys>.log.
Aggregate: runs/matrix/aggregate.json after the last run.

Cost = gateway-billed estimate at the default group:
  $/M = model_ratio x group_ratio x 2 (QuotaPerUnit=500000),
  output = input price x completion_ratio.
"""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]  # runs/scripts/ -> pipeline
sys.path.insert(0, str(ROOT))

MODELS = ["gpt-5.6-terra", "deepseek-v4-flash", "claude-sonnet-5"]
RUN_ORDER = (
    [("codex", m) for m in MODELS]
    + [("claude-code", m) for m in MODELS]
    + [("ours", m) for m in MODELS]
)

# Gateway-billed $/M (input, output) at default group ratio 1.
PRICES = {
    "claude-sonnet-5": (75.0, 75.0),      # ratio 37.5, completion_ratio 1
    "gpt-5.6-terra": (75.0, 450.0),       # ratio 37.5, completion_ratio 6
    "deepseek-v4-flash": (3.0, 9.0),      # ratio 1.5, completion_ratio 3
}

BENCH = Path(
    os.environ.get("DS_BENCHMARK_ROOT", str(ROOT / "data" / "DataSpace-Benchmark"))
)
MATRIX = ROOT / "runs" / "matrix"
MATRIX.mkdir(parents=True, exist_ok=True)
STATUS = MATRIX / "status.json"


def status_update(rid: str, state: str, extra: dict | None = None) -> None:
    st = json.loads(STATUS.read_text()) if STATUS.is_file() else {}
    entry = {"state": state, "updated": time.strftime("%Y-%m-%d %H:%M:%S")}
    if extra:
        entry.update(extra)
    st[rid] = entry
    STATUS.write_text(json.dumps(st, indent=2))


def run_one(system: str, model: str) -> None:
    rid = f"{model}__{system}"
    run_root = MATRIX / rid
    marker = run_root / f"evaluation_{system}.json"
    if marker.is_file():
        print(f"[skip] {rid} already evaluated", flush=True)
        status_update(rid, "done")
        return

    env = os.environ.copy()
    env.update(
        {
            "DS_MODEL": model,
            # Flapping gateway: tasks lose minutes to mid-session 401 retries,
            # so the wall-clock budget must exceed the default 1800s.
            "DS_TASK_TIMEOUT_SEC": "5400",
            # The gateway auth flaps between healthy and broken backend nodes.
            # Long per-task infra retry budget (linear backoff) lets each task
            # outlast a bad phase instead of being recorded as a false failure.
            "DS_MAX_INFRA_RETRIES": "40",
            "DS_INFRA_RETRY_BACKOFF_SEC": "30",
            "DS_BENCHMARK_ROOT": str(BENCH),
            "PYTHONPATH": str(ROOT) + os.pathsep + env.get("PYTHONPATH", ""),
        }
    )
    if system == "ours":
        env["DS_GATEWAY_MODE"] = "openai"
        env["DS_ANSWER_CONTRACT"] = "1"

    print(f"[start] {rid}", flush=True)
    status_update(rid, "running")
    log_path = MATRIX / f"{rid}.log"
    records = run_root / system / "records"
    n_records = len(list(records.glob("*.json"))) if records.is_dir() else 0
    with log_path.open("a") as log:
        if n_records >= 60:
            # Orphaned run already produced all records; only evaluate.
            print(f"[resume] {rid}: {n_records} records exist, skip run", flush=True)
        else:
            print(f"[run] {rid} ({n_records} records exist)", flush=True)
            subprocess.run(
                [
                    sys.executable, "run_eval.py", "run",
                    "--systems", system,
                    "--num-tasks", "60",
                    "--seed", "20261007",
                    "--concurrency", "4",
                    "--run-root", str(run_root),
                ],
                cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT,
            )
        evaluator = ROOT / "dataspace_evaluation" / "evaluate.py"
        subprocess.run(
            [
                sys.executable, str(evaluator),
                "--prediction-root", str(run_root / system / "predictions"),
                "--gold-root", str(BENCH / "output"),
                "--config-root", str(BENCH / "evaluation" / "configs"),
                "--output", str(marker),
            ],
            stdout=log, stderr=subprocess.STDOUT,
        )
    ok = marker.is_file()
    status_update(rid, "done" if ok else "eval_failed")
    print(f"[end] {rid} evaluated={ok}", flush=True)


def run_usage_total(run_root: Path, system: str) -> dict:
    """Sum usage across task records (authoritative token accounting).

    Normalizes key names: claude/ours records use input_tokens/output_tokens;
    codex records use prompt_tokens/completion_tokens.
    """
    total = {
        "input_tokens": 0, "output_tokens": 0,
        "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0,
    }
    records = run_root / system / "records"
    if not records.is_dir():
        return total
    for rec in records.glob("*.json"):
        try:
            r = json.loads(rec.read_text())
        except Exception:
            continue
        u = r.get("usage") or {}
        inp = u.get("input_tokens", u.get("prompt_tokens", 0)) or 0
        out = u.get("output_tokens", u.get("completion_tokens", 0)) or 0
        if isinstance(inp, (int, float)):
            total["input_tokens"] += int(inp)
        if isinstance(out, (int, float)):
            total["output_tokens"] += int(out)
        for k in ("cache_read_input_tokens", "cache_creation_input_tokens"):
            v = u.get(k)
            if isinstance(v, (int, float)):
                total[k] += int(v)
    return total


def aggregate() -> None:
    rows = []
    for system, model in RUN_ORDER:
        rid = f"{model}__{system}"
        run_root = MATRIX / rid
        marker = run_root / f"evaluation_{system}.json"
        if not marker.is_file():
            rows.append({"run": rid, "state": "pending"})
            continue
        ev = json.loads(marker.read_text())
        usage = run_usage_total(run_root, system)
        pin, pout = PRICES[model]
        cost = (
            usage["input_tokens"] / 1e6 * pin
            + usage["output_tokens"] / 1e6 * pout
        )
        rows.append(
            {
                "run": rid,
                "tasks": ev.get("task_count"),
                "correct": ev.get("passed_task_count"),
                "accuracy": ev.get("task_accuracy"),
                "usage": usage,
                "cost_usd_gateway": round(cost, 2),
            }
        )
    agg = {
        "generated": time.strftime("%Y-%m-%d %H:%M:%S"),
        "seed": 20261007,
        "num_tasks": 60,
        "price_basis": "gateway-billed, default group, QuotaPerUnit=500000",
        "runs": rows,
    }
    (MATRIX / "aggregate.json").write_text(json.dumps(agg, indent=2))
    print("\n=== MATRIX AGGREGATE ===", flush=True)
    for r in rows:
        if r.get("accuracy") is None:
            print(f"  {r['run']}: {r['state']}")
        else:
            print(
                f"  {r['run']}: acc={r['accuracy']:.1%} "
                f"({r['correct']}/{r['tasks']}) "
                f"in={r['usage']['input_tokens']} out={r['usage']['output_tokens']} "
                f"cost≈${r['cost_usd_gateway']}"
            )


def wait_for_active_runs() -> None:
    """Block until any run left 'running' by a previous parent kill completes.

    The orphaned run_eval keeps writing records; its evaluation marker is
    produced by THIS script after the wait, so poll on records stalling is
    not enough — instead wait until the orphan process is gone.
    """
    while True:
        out = subprocess.run(
            ["pgrep", "-f", "run_eval.py run"], capture_output=True, text=True
        )
        if not out.stdout.strip():
            return
        print("[wait] orphan run_eval still active; sleeping 60s", flush=True)
        time.sleep(60)


def main() -> None:
    # Single-instance lock: two matrices racing on the same run dirs corrupt
    # records and workspaces (observed). Exit if another instance is alive.
    out = subprocess.run(
        ["pgrep", "-f", "matrix_dataspace_run.py"], capture_output=True, text=True
    )
    others = [p for p in out.stdout.split() if int(p) != os.getpid()]
    if others:
        sys.exit(f"another matrix instance is already running: {others}")
    print(f"matrix start: {len(RUN_ORDER)} runs, bench={BENCH}", flush=True)
    wait_for_active_runs()
    for system, model in RUN_ORDER:
        run_one(system, model)
    aggregate()
    print("MATRIX ALL DONE", flush=True)


if __name__ == "__main__":
    main()
