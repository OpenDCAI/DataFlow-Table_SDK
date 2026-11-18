"""Cheap progress snapshot for multimodel baseline runs."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

BASE = Path(__file__).resolve().parents[1] / "new-eval" / "multimodel"
MODELS = ["gpt-5.6-terra", "deepseek-v4-flash"]
SYSTEMS = ["metagpt", "deepanalyze", "miniswe"]


def main() -> None:
    print(f"{'run':<42}{'records':>8}{'ok':>6}{'evals':>7}")
    for model in MODELS:
        for system in SYSTEMS:
            root = BASE / f"{model}__{system}"
            records = root / system / "records"
            preds = root / system / "predictions"
            n = ok = 0
            if records.is_dir():
                for rec in records.glob("*.json"):
                    n += 1
                    try:
                        if json.loads(rec.read_text()).get("ok"):
                            ok += 1
                    except Exception:
                        pass
            marker = root / f"evaluation_{system}.json"
            print(f"{model+'__'+system:<42}{n:>8}{ok:>6}{'yes' if marker.is_file() else 'no':>7}")
    alive = subprocess.run(
        ["pgrep", "-f", "multimodel_baselines_run.py"], capture_output=True, text=True
    ).stdout.strip()
    evaluated = sum(
        1
        for m in MODELS
        for s in SYSTEMS
        if (BASE / f"{m}__{s}" / f"evaluation_{s}.json").is_file()
    )
    print(f"\nrunner: {'running' if alive else 'stopped'}; evaluated {evaluated}/6")
    print(f"report: {'yes' if (BASE / 'REPORT.md').is_file() else 'no'}")


if __name__ == "__main__":
    main()
