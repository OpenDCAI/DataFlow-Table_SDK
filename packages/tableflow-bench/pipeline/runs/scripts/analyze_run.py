"""Analyze a verification run: effect + efficiency metrics, routing audits.

Reads the run's records (usage, productive time), evaluation.json (pass
verdicts), and the per-task driver payloads (plan, routing digests with
artifact verdicts) to produce the experiment tables.
"""
import json
import sys
from pathlib import Path
import statistics

ROOT = Path("/Users/kellan/Project/DataFlow-Table_SDK/packages/tableflow-bench/pipeline")


def analyze(run: str, targets: list[str], controls: list[str]) -> None:
    run_dir = ROOT / "runs" / run
    ev = json.loads((run_dir / "evaluation.json").read_text())
    verdicts = {t["task_id"]: t for t in ev["tasks"]}

    print(f"=== {run}: effect + efficiency ===")
    rows = []
    for tid in targets + controls:
        rec_path = run_dir / "ours" / "records" / f"{tid}.json"
        if not rec_path.is_file():
            print(f"  {tid}: no record")
            continue
        rec = json.loads(rec_path.read_text())
        u = rec.get("usage") or {}
        ins = (u.get("input_tokens") or 0) + (u.get("cache_read_input_tokens") or 0) + (u.get("cache_creation_input_tokens") or 0)
        outs = u.get("output_tokens") or 0
        cost = (ins * 3 + outs * 15) / 1e6
        v = verdicts.get(tid, {})
        bucket = "T" if tid in targets else "C"
        rows.append((tid, bucket, v.get("passed"), v.get("error_code"),
                     ins, outs, cost, rec.get("productive_time_sec") or 0))

    print(f"{'task':10s} {'bkt':3s} {'pass':5s} {'error':24s} {'in(K)':>8s} {'cost$':>7s} {'time':>6s}")
    for tid, b, p, e, ins, outs, cost, t in rows:
        print(f"{tid:10s} {b:3s} {str(p):5s} {str(e or '')[:24]:24s} {ins/1e3:8.0f} {cost:7.2f} {t:6.0f}s")

    tp = sum(1 for r in rows if r[1] == "T" and r[2])
    cp = sum(1 for r in rows if r[1] == "C" and r[2])
    tot_in = sum(r[4] for r in rows)
    tot_out = sum(r[5] for r in rows)
    times = [r[7] for r in rows if r[7]]
    print(f"\ntargets {tp}/{len(targets)} | controls {cp}/{len(controls)}")
    print(f"in={tot_in/1e6:.2f}M out={tot_out/1e3:.0f}K cost=${(tot_in*3+tot_out*15)/1e6:.2f} "
          f"mean={statistics.mean(times):.0f}s median={statistics.median(times):.0f}s")

    # ---- routing audit: plan emission + chains + boundary verdicts ----
    print(f"\n--- routing audit (plan emission / chains / boundary verdicts) ---")
    plan_emitted = 0
    n = 0
    for tid in targets + controls:
        w = run_dir / "ours" / "work" / tid / "stdout.log"
        if not w.is_file():
            continue
        try:
            payload = json.loads(w.read_text().strip().splitlines()[-1])
        except Exception:
            continue
        n += 1
        plan = payload.get("plan") or ""
        routing = payload.get("routing") or {}
        arts = routing.get("artifacts") or []
        suspects = [a for a in arts if (a.get("verification") or {}).get("status") == "suspect"]
        chains = [a["stage"] for a in arts]
        chain = "+".join(chains) if chains else None
        if chain is None:
            # Pre-registry runs: recover the chain from recorded tool calls.
            names = [
                str(c.get("name") or "")
                for c in payload.get("tool_calls") or []
            ]
            stages = [n0.split("run_")[-1] for n0 in names if "run_" in n0]
            chain = "+".join(stages) if stages else "direct"
        if plan:
            plan_emitted += 1
        print(f"  {tid}: plan={'Y' if plan else 'n'} chain={chain} "
              f"artifacts={len(arts)} suspect={len(suspects)}")
    print(f"plan emission: {plan_emitted}/{n}")


if __name__ == "__main__":
    run = sys.argv[1]
    tlist = json.loads((ROOT / "runs" / run / "task_list.json").read_text())
    targets = json.loads(sys.argv[2]) if len(sys.argv) > 2 else tlist
    controls = json.loads(sys.argv[3]) if len(sys.argv) > 3 else []
    analyze(run, targets, controls)
