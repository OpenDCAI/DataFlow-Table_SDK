"""External-system comparison + system-layer ablations (claude-sonnet-5).

Phase 1 (user order): MetaGPT -> DeepAnalysis(DeepAnalyze) -> Mini-SWE-Agent,
each on the 60 DataSpace tasks that have ground truth.
Phase 2: system-layer ablations of our framework:
  full            (delivery contract + semantic self-check + stage registry)
  no-selfcheck    (delivery contract only)
  no-verify       (neither verification round)
  no-stages       (verification on, empty stage registry = router self-solves)

Everything is resumable: a run with evaluation_<system>.json is skipped.
Progress: runs/new-eval/status.json. Logs: runs/new-eval/logs/<id>.log.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]  # runs/scripts -> pipeline
sys.path.insert(0, str(ROOT))

MODEL = "claude-sonnet-5-so"
BENCH = Path(
    os.environ.get("DS_BENCHMARK_ROOT", "/Users/kellan/Project/DataFlow-Table_SDK-data/DataSpace-Benchmark")
)
BASE = ROOT / "runs" / "new-eval"
STATUS = BASE / "status.json"
# Claude Sonnet list prices (USD per million tokens). The earlier matrix
# script used the gateway's model-ratio conversion ($75/$75), which does not
# match the account bill; the billing endpoint reconciles with $3/$15.
PRICE_IN = 3.0
PRICE_OUT = 15.0
PRICE_CACHE_READ = 0.30
PRICE_CACHE_WRITE = 3.75

PYTHONS = {
    "metagpt": "/opt/homebrew/Caskroom/miniconda/base/envs/metagpt-eval/bin/python",
    "deepanalyze": "/opt/homebrew/Caskroom/miniconda/base/envs/deepanalyze-eval/bin/python",
    "miniswe": "/opt/homebrew/Caskroom/miniconda/base/envs/miniswe-eval/bin/python",
}

EXTERNALS = [
    ("metagpt", "MetaGPT", "metagpt"),
    ("deepanalyze", "DeepAnalysis (DeepAnalyze)", "deepanalyze"),
    ("miniswe", "Mini-SWE-Agent", "miniswe"),
]

ABLATIONS = [
    ("full", "Full system (contract + self-check + stages)",
     {"DS_ANSWER_CONTRACT": "1", "DS_SELF_CHECK": "1"}),
    ("no-selfcheck", "w/o semantic self-check",
     {"DS_ANSWER_CONTRACT": "1", "DS_SELF_CHECK": "0"}),
    ("no-verify", "w/o all delivery verification",
     {"DS_ANSWER_CONTRACT": "0", "DS_SELF_CHECK": "0"}),
    ("no-stages", "w/o stage composition (empty registry)",
     {"DS_ANSWER_CONTRACT": "1", "DS_SELF_CHECK": "1", "DS_NO_STAGES": "1"}),
]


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


def gateway_quota_ok() -> bool:
    """Check the real remaining balance, not a one-token chat probe.

    Measured 2026-11-16: with $0.0035 remaining a 1-token call can still
    succeed while every real task request gets 403, so the probe restarted the
    queue into an exhausted account. The billing endpoint is authoritative.
    """
    script = ROOT / "runs" / "scripts" / "quota_check.py"
    proc = subprocess.run(
        [sys.executable, str(script)], capture_output=True, text=True
    )
    print((proc.stdout or proc.stderr).strip(), flush=True)
    return proc.returncode == 0


def status_update(rid: str, state: str, extra: dict | None = None) -> None:
    st = json.loads(STATUS.read_text()) if STATUS.is_file() else {}
    entry = {"state": state, "updated": time.strftime("%Y-%m-%d %H:%M:%S")}
    if extra:
        entry.update(extra)
    st[rid] = entry
    STATUS.parent.mkdir(parents=True, exist_ok=True)
    STATUS.write_text(json.dumps(st, ensure_ascii=False, indent=2))


def base_env() -> dict[str, str]:
    env = os.environ.copy()
    env.update(
        {
            "DS_MODEL": MODEL,
            "DS_TASK_TIMEOUT_SEC": "5400",
            "DS_MAX_INFRA_RETRIES": "40",
            "DS_INFRA_RETRY_BACKOFF_SEC": "30",
            "DS_BENCHMARK_ROOT": str(BENCH),
            "PYTHONPATH": str(ROOT) + os.pathsep + env.get("PYTHONPATH", ""),
        }
    )
    return env


def run_one(rid: str, system: str, run_root: Path, env_extra: dict[str, str]) -> bool:
    marker = run_root / f"evaluation_{system}.json"
    if marker.is_file():
        status_update(rid, "done")
        return True
    if not gateway_quota_ok():
        status_update(rid, "quota_blocked")
        raise SystemExit("gateway quota exhausted; queue paused until recharge")
    env = base_env()
    env.update(env_extra)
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
                    "--concurrency", "4",
                    "--run-root", str(run_root),
                ],
                cwd=ROOT,
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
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
            cwd=ROOT,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
    ok = marker.is_file()
    status_update(rid, "done" if ok else "eval_failed", {"records": n_records})
    print(f"[end] {rid} evaluated={ok}", flush=True)
    return ok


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
        # Some gateway replies put the real count only in completion_tokens.
        if out == 0:
            out = int(usage.get("completion_tokens") or 0)
        cache_read = int(usage.get("cache_read_input_tokens") or 0)
        cache_write = int(usage.get("cache_creation_input_tokens") or 0)
        if inp > 0 or out > 0 or cache_read > 0 or cache_write > 0:
            total["tasks_with_usage"] += 1
        if inp > 0:
            total["input_tokens"] += inp
        if out > 0:
            total["output_tokens"] += out
        if cache_read > 0:
            total["cache_read_input_tokens"] += cache_read
        if cache_write > 0:
            total["cache_creation_input_tokens"] += cache_write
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
    pos = 0.95 * (n - 1)
    lo = int(pos)
    p95 = times[lo] + (times[min(lo + 1, n - 1)] - times[lo]) * (pos - lo)
    return {
        "mean": round(sum(times) / n, 1),
        "p50": round(times[int(0.5 * (n - 1))], 1),
        "p90": round(times[min(n - 1, int(0.9 * (n - 1)))], 1),
        "p95": round(p95, 1),
        "max": round(times[-1], 1),
    }


def summarize(run_root: Path, system: str) -> dict:
    marker = run_root / f"evaluation_{system}.json"
    if not marker.is_file():
        return {"state": "pending"}
    ev = json.loads(marker.read_text())
    usage = usage_total(run_root, system)
    cost = (
        usage["input_tokens"] / 1e6 * PRICE_IN
        + usage["output_tokens"] / 1e6 * PRICE_OUT
        + usage["cache_read_input_tokens"] / 1e6 * PRICE_CACHE_READ
        + usage["cache_creation_input_tokens"] / 1e6 * PRICE_CACHE_WRITE
    )
    return {
        "state": "done",
        "tasks": ev.get("task_count"),
        "correct": ev.get("passed_task_count"),
        "accuracy": ev.get("task_accuracy"),
        "time_sec": time_stats(run_root, system),
        "usage": usage,
        "cost_usd_gateway": round(cost, 2),
    }


def aggregate() -> None:
    report = {
        "generated": time.strftime("%Y-%m-%d %H:%M:%S"),
        "model": MODEL,
        "model_note": (
            "MetaGPT/DeepAnalysis rerun and no-stages used claude-sonnet-5-so "
            "(alias; no-stages on native Anthropic prompt caching); "
            "Mini-SWE-Agent and full/no-selfcheck/no-verify used claude-sonnet-5"
        ),
        "tasks": 60,
        "seed": 20261007,
        "price_basis": (
            "Claude Sonnet list: $3/M input, $15/M output, "
            "$0.30/M cache read, $3.75/M cache write"
        ),
        "external_systems": {},
        "ablations": {},
    }
    for rid, label, _python in EXTERNALS:
        report["external_systems"][label] = summarize(BASE / rid, rid)
    for variant, label, _flags in ABLATIONS:
        report["ablations"][label] = summarize(
            BASE / "ablations" / variant, "ours"
        )
    matrix_agg = ROOT / "runs" / "matrix" / "aggregate.json"
    if matrix_agg.is_file():
        try:
            data = json.loads(matrix_agg.read_text())
            report["reference_matrix"] = [
                r for r in data.get("runs", [])
                if "claude-sonnet-5" in r.get("run", "")
            ]
        except Exception:
            pass
    (BASE / "aggregate.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    write_report(report)


def _fmt(value, digits=1, pct=False):
    if value is None:
        return "n/a"
    if pct:
        return f"{value:.1%}"
    if isinstance(value, float):
        return f"{value:,.{digits}f}"
    return f"{value:,}" if isinstance(value, int) else str(value)


def write_report(report: dict) -> None:
    lines = [
        "# DataSpace: external systems and system-layer ablations",
        "",
        f"- model: `{report['model']}` (no-stages alias; external/other ablations: claude-sonnet-5)",
        f"- model note: {report.get('model_note', '')}",
        f"- tasks: {report['tasks']} with ground truth, seed {report['seed']}",
        "- deliverable: `prediction.csv` in the task workspace",
        "- time limit: 5400 s/task; cost basis: $3/M input, $15/M output, "
        "$0.30/M cache read, $3.75/M cache write",
        "",
        "## External systems",
        "",
        "| system | accuracy | correct | time mean (s) | time p95 (s) | input tok | output tok | cache rd | cache wr | cost (USD) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for label, row in report["external_systems"].items():
        if row.get("state") != "done":
            lines.append(f"| {label} | pending | | | | | | | | |")
            continue
        t = row["time_sec"]
        u = row["usage"]
        lines.append(
            f"| {label} | {_fmt(row['accuracy'], pct=True)} | "
            f"{row['correct']}/{row['tasks']} | {_fmt(t['mean'])} | {_fmt(t['p95'])} | "
            f"{_fmt(u['input_tokens'])} | {_fmt(u['output_tokens'])} | "
            f"{_fmt(u.get('cache_read_input_tokens', 0))} | "
            f"{_fmt(u.get('cache_creation_input_tokens', 0))} | "
            f"${_fmt(row['cost_usd_gateway'], 2)} |"
        )
    lines += [
        "",
        "## System-layer ablations (ours)",
        "",
        "| variant | accuracy | correct | Δ vs full | time mean (s) | time p95 (s) | input tok | output tok | cache rd | cache wr | cost (USD) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    full_acc = None
    for label, row in report["ablations"].items():
        if label.startswith("Full system") and row.get("state") == "done":
            full_acc = row.get("accuracy")
            break
    for label, row in report["ablations"].items():
        if row.get("state") != "done":
            lines.append(f"| {label} | pending | | | | | | | | |")
            continue
        delta = ""
        if full_acc is not None and label != "Full system (contract + self-check + stages)":
            delta = f"{(row['accuracy'] - full_acc):+.1%}"
        t = row["time_sec"]
        u = row["usage"]
        lines.append(
            f"| {label} | {_fmt(row['accuracy'], pct=True)} | "
            f"{row['correct']}/{row['tasks']} | {delta} | {_fmt(t['mean'])} | {_fmt(t['p95'])} | "
            f"{_fmt(u['input_tokens'])} | {_fmt(u['output_tokens'])} | "
            f"{_fmt(u.get('cache_read_input_tokens', 0))} | "
            f"{_fmt(u.get('cache_creation_input_tokens', 0))} | "
            f"${_fmt(row['cost_usd_gateway'], 2)} |"
        )
    ref = report.get("reference_matrix") or []
    if ref:
        lines += ["", "## Prior 3×3 matrix reference (claude-sonnet-5)", ""]
        for row in ref:
            acc = row.get("accuracy")
            if acc is None:
                continue
            lines.append(
                f"- {row['run']}: {acc:.1%} "
                f"({row.get('correct')}/{row.get('tasks')})"
            )
    lines += [
        "",
        "## System definitions",
        "",
        "- **MetaGPT**: DataInterpreter (plan mode) + strict code finalizer",
        "  (MetaGPT LLM + ExecuteNbCode) + answer-contract shape repair;",
        "  local workspace, gateway chat model.",
        "- **DeepAnalysis**: DeepAnalyze multi-round code protocol, 20 rounds with a",
        "  last-3-round finalization nudge; OpenAI-compatible wire.",
        "- **Mini-SWE-Agent**: mini-swe-agent v2 default bash loop, 60 steps.",
        "- Ablations change only the system plane: verification rounds and the stage",
        "  registry. The four business modules are untouched.",
    ]
    (BASE / "REPORT.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def wait_for_active_runs() -> None:
    while True:
        out = subprocess.run(
            ["pgrep", "-f", "run_eval.py run"], capture_output=True, text=True
        )
        if not out.stdout.strip():
            return
        print("[wait] orphan run_eval still active; sleeping 60s", flush=True)
        time.sleep(60)


def main() -> None:
    load_local_key()
    if not os.environ.get("DS_GATEWAY_API_KEY"):
        sys.exit("DS_GATEWAY_API_KEY missing (~/.tableflow-eval.env)")
    BASE.mkdir(parents=True, exist_ok=True)
    out = subprocess.run(
        ["pgrep", "-f", "external_ablation_run.py"], capture_output=True, text=True
    )
    others = [p for p in out.stdout.split() if int(p) != os.getpid()]
    if others:
        sys.exit(f"another external/ablation runner is active: {others}")
    print(f"start: bench={BENCH}, base={BASE}", flush=True)
    wait_for_active_runs()

    for rid, _label, _python in EXTERNALS:
        env_extra = {
            "DS_GATEWAY_MODE": "openai",
            "DS_MINISWE_PYTHON": PYTHONS["miniswe"],
            "DS_METAGPT_PYTHON": PYTHONS["metagpt"],
            "DS_DEEPANALYZE_PYTHON": PYTHONS["deepanalyze"],
        }
        run_one(rid, rid, BASE / rid, env_extra)

    for variant, _label, flags in ABLATIONS:
        # Native Anthropic wire: the claude-sonnet-5-so alias supports it and
        # the SDK sends cache_control; the smoke showed 434k cache-read tokens.
        env_extra = {"DS_GATEWAY_MODE": "anthropic", **flags}
        run_one(f"ablation-{variant}", "ours", BASE / "ablations" / variant, env_extra)

    aggregate()
    print("EXTERNAL + ABLATION ALL DONE", flush=True)


if __name__ == "__main__":
    main()
