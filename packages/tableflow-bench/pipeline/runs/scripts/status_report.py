"""Cheap progress snapshot for the external-system + ablation runs."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

BASE = Path(__file__).resolve().parents[1] / "new-eval"

RUNS = [
    ("metagpt", "metagpt", BASE / "metagpt"),
    ("deepanalyze", "deepanalyze", BASE / "deepanalyze"),
    ("miniswe", "miniswe", BASE / "miniswe"),
    ("ablation-full", "ours", BASE / "ablations" / "full"),
    ("ablation-no-selfcheck", "ours", BASE / "ablations" / "no-selfcheck"),
    ("ablation-no-verify", "ours", BASE / "ablations" / "no-verify"),
    ("ablation-no-stages", "ours", BASE / "ablations" / "no-stages"),
]


def main() -> None:
    print(f"{'run':<24}{'records':>8}{'ok':>6}{'preds':>7}{'acc':>8}  state")
    done = 0
    for rid, system, root in RUNS:
        records = root / system / "records"
        preds = root / system / "predictions"
        n_records = n_ok = n_preds = 0
        if records.is_dir():
            for rec in records.glob("*.json"):
                n_records += 1
                try:
                    if json.loads(rec.read_text()).get("ok"):
                        n_ok += 1
                except Exception:
                    pass
        if preds.is_dir():
            n_preds = sum(1 for p in preds.glob("*/prediction.csv") if p.stat().st_size > 0)
        marker = root / f"evaluation_{system}.json"
        acc = ""
        state = "pending"
        if marker.is_file():
            done += 1
            try:
                ev = json.loads(marker.read_text())
                acc = f"{ev.get('task_accuracy', 0):.1%}"
            except Exception:
                acc = "?"
            state = "evaluated"
        elif n_records:
            state = "running"
        print(f"{rid:<24}{n_records:>8}{n_ok:>6}{n_preds:>7}{acc:>8}  {state}")

    alive = subprocess.run(
        ["pgrep", "-f", "external_ablation_run.py"], capture_output=True, text=True
    ).stdout.strip()
    print(f"\norchestrator: {'running' if alive else 'stopped'}; evaluated {done}/{len(RUNS)} runs")
    print(f"aggregate: {'yes' if (BASE / 'aggregate.json').is_file() else 'no'}")


if __name__ == "__main__":
    main()
