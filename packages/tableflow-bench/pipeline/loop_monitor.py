"""Autonomous improvement loop for the DataSpace benchmark.

Runs every 10 minutes (launched by a repeating scheduler):
  1. Track the active batch (small verify -> full 60-task run).
  2. When a batch finishes: score it, compare against v2 / CC / Codex baselines.
  3. If the small verify looks good -> launch the full 60-task run automatically.
  4. If results are below target -> diagnose top failure modes, then report
     the next optimization (the human approves code changes; this loop does
     not edit code, it drives measurement and escalation).
  5. Always record token / cost / time metrics per completed batch.

State file: packages/tableflow-bench/pipeline/runs/loop_state.json
Log file:   packages/tableflow-bench/pipeline/runs/loop.log
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path("/Users/kellan/Project/DataFlow-Table_SDK/packages/tableflow-bench/pipeline")
PY = "/opt/homebrew/Caskroom/miniconda/base/envs/tableflow/bin/python"
STATE = ROOT / "runs" / "loop_state.json"
LOG = ROOT / "runs" / "loop.log"

IN_PRICE, OUT_PRICE = 3.0, 15.0  # $/M tokens
CC_BASELINE = 0.383
CODEX_BASELINE = 0.250
V2_BASELINE = 0.283


def log(msg: str) -> None:
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    print(line)
    with LOG.open("a") as fh:
        fh.write(line + "\n")


def load_state() -> dict:
    if STATE.is_file():
        return json.loads(STATE.read_text())
    return {"phase": "small_verify", "run": "path1-verify", "history": []}


def save_state(state: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(state, ensure_ascii=False, indent=2))


def gold_ids() -> set[str]:
    out = set()
    for d in (ROOT / "data/DataSpace-Benchmark/output").iterdir():
        if (d / "gold.csv").is_file():
            out.add(d.name)
    return out


def score(run: str) -> dict:
    """Run the official evaluator on a run dir; return pass map + accuracy."""
    out = ROOT / f"runs/{run}/loop_eval.json"
    r = subprocess.run(
        [PY, "dataspace_evaluation/evaluate.py",
         "--prediction-root", str(ROOT / f"runs/{run}/ours/predictions"),
         "--gold-root", "data/DataSpace-Benchmark/output",
         "--config-root", "data/DataSpace-Benchmark/evaluation/configs",
         "--output", str(out)],
        capture_output=True, text=True, cwd=ROOT,
    )
    if r.returncode != 0:
        return {"error": r.stderr[-200:]}
    ev = json.loads(out.read_text())
    per = {}
    for k, v in ev.items():
        if isinstance(v, list) and v and isinstance(v[0], dict):
            per = {x.get("task_id"): x.get("passed") for x in v}
            break
    return {"per": per, "passed": ev.get("passed_task_count"), "total": ev.get("task_count")}


def metrics(run: str, tasks: list[str]) -> dict:
    """Token / cost / time over the run's records, restricted to task ids."""
    tin = tout = 0
    times = []
    for t in tasks:
        f = ROOT / f"runs/{run}/ours/records/{t}.json"
        if not f.is_file():
            continue
        u = json.loads(f.read_text()).get("usage") or {}
        tin += int(u.get("input_tokens") or 0) + int(u.get("cache_read_input_tokens") or 0) + int(u.get("cache_creation_input_tokens") or 0)
        tout += int(u.get("output_tokens") or 0)
        times.append(json.loads(f.read_text()).get("productive_time_sec") or 0)
    cost = tin / 1e6 * IN_PRICE + tout / 1e6 * OUT_PRICE
    import statistics as st
    return {
        "tasks": len(times),
        "input_tokens": tin,
        "output_tokens": tout,
        "cost_usd": round(cost, 2),
        "time_mean_s": round(st.mean(times), 0) if times else 0,
        "time_median_s": round(st.median(times), 0) if times else 0,
    }


def batch_alive(pattern: str) -> bool:
    r = subprocess.run(["pgrep", "-f", pattern], capture_output=True, text=True)
    return bool(r.stdout.strip())


def main() -> None:
    state = load_state()
    run = state["run"]
    phase = state["phase"]

    # 1. Batch progress
    rec_dir = ROOT / f"runs/{run}/ours/records"
    done = {f.stem for f in rec_dir.glob("*.json")} if rec_dir.is_dir() else set()
    scorable = done & gold_ids()
    alive = batch_alive(f"{run}_run") or batch_alive("path1_verify_run") or batch_alive("full_eval_run")
    log(f"phase={phase} run={run} records={len(done)} scorable={len(scorable)} alive={alive}")

    if alive:
        return  # still running; next tick will re-check

    # 2. Batch finished (or never started) -> score it
    result = score(run)
    if "error" in result:
        log(f"scoring failed: {result['error']}")
        return
    per = result["per"]
    gold = gold_ids()
    evaluable = [t for t in per if t in gold]
    passed = [t for t in evaluable if per.get(t)]
    acc = len(passed) / len(evaluable) if evaluable else 0
    m = metrics(run, evaluable)
    log(f"scored {run}: {len(passed)}/{len(evaluable)} = {acc:.1%} | {m}")

    state.setdefault("history", []).append(
        {"run": run, "acc": round(acc, 3), "passed": len(passed), "n": len(evaluable), **m, "ts": time.time()}
    )

    if phase == "small_verify":
        # compare against v2 on the same task set (the run's OWN task list,
        # not the evaluator's fixed-60 denominator)
        tl = ROOT / f"runs/{run}/task_list.json"
        same = json.loads(tl.read_text()) if tl.is_file() else evaluable
        v2 = score("main-v2")
        v2per = v2.get("per", {})
        v2_pass = sum(1 for t in same if v2per.get(t))
        new_pass = sum(1 for t in same if per.get(t))
        regressed = [t for t in same if v2per.get(t) and not per.get(t)]
        log(f"same-set vs v2: {new_pass}/{len(same)} vs {v2_pass}/{len(same)}")
        if regressed:
            log(f"REGRESSION detected on {regressed} -> diagnosis before any escalation")
            state["phase"] = "diagnose"
            save_state(state)
            return
        if new_pass > v2_pass:
            log("small verify IMPROVED with zero regression -> launching full 60-task run")
            state["phase"] = "full"
            state["run"] = "main-v3"
            save_state(state)
            subprocess.Popen(
                [PY, "/Users/kellan/Project/DataFlow-Table_SDK/packages/tableflow-bench/pipeline/runs/scripts/full_eval_run.py"],
                stdout=open(ROOT / "runs/main-v3-batch.log", "w"),
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            return
        else:
            log("small verify did NOT improve -> needs diagnosis before retry")
            state["phase"] = "diagnose"
            save_state(state)
            return

    elif phase == "full":
        log(f"full run finished: {acc:.1%} vs CC {CC_BASELINE:.1%} vs codex {CODEX_BASELINE:.1%}")
        if acc > CC_BASELINE:
            log("GOAL REACHED: exceeds claude-code")
            state["phase"] = "done"
            save_state(state)
        else:
            log("below CC -> diagnosis needed for next optimization round")
            state["phase"] = "diagnose"
            save_state(state)


if __name__ == "__main__":
    main()
