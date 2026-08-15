"""Download the pinned benchmark revisions into ignored local data folders.

Examples:
  python packages/tableflow-bench/scripts/download_benchmarks.py --all
  python packages/tableflow-bench/scripts/download_benchmarks.py --analysis
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
from pathlib import Path


DABENCH_REV = "b455d578e30fee513abd79936cbdf7a6de026cb5"
T2R_REV = "c68eff25ed64b91e17ed7a8aed8be88f3adc1562"
VISEVAL_REV = "e31f904bce65b029d2b5fa0edb3be786a73a5452"


def _git_clone(url: str, revision: str, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if (destination / ".git").exists():
        subprocess.run(["git", "-C", str(destination), "fetch", "--depth=1", "origin", revision], check=True)
        subprocess.run(["git", "-C", str(destination), "checkout", "--detach", revision], check=True)
        return
    subprocess.run(["git", "clone", "--filter=blob:none", "--no-checkout", url, str(destination)], check=True)
    subprocess.run(["git", "-C", str(destination), "fetch", "--depth=1", "origin", revision], check=True)
    subprocess.run(["git", "-C", str(destination), "checkout", "--detach", revision], check=True)


def download_dabench(destination: Path) -> None:
    from huggingface_hub import snapshot_download
    destination.mkdir(parents=True, exist_ok=True)
    snapshot_download(
        "infiagent/DABench",
        repo_type="dataset",
        revision=DABENCH_REV,
        local_dir=str(destination),
        endpoint=os.environ.get("HF_ENDPOINT") or None,
        etag_timeout=float(os.environ.get("HF_HUB_ETAG_TIMEOUT", "120")),
        max_workers=int(os.environ.get("HF_HUB_MAX_WORKERS", "2")),
    )


def download_t2r(destination: Path) -> None:
    _git_clone("https://github.com/Tele-AI/TeleTableBench.git", T2R_REV, destination)


def download_viseval(destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if (destination / ".git").exists():
        subprocess.run(["git", "-C", str(destination), "fetch", "--depth=1", "origin", VISEVAL_REV], check=True)
        subprocess.run(["git", "-C", str(destination), "checkout", "--detach", VISEVAL_REV], check=True)
        return
    subprocess.run(["git", "clone", "--filter=blob:none", "--no-checkout", "https://github.com/microsoft/VisEval.git", str(destination)], check=True)
    subprocess.run(["git", "-C", str(destination), "fetch", "--depth=1", "origin", VISEVAL_REV], check=True)
    subprocess.run(["git", "-C", str(destination), "checkout", "--detach", VISEVAL_REV], check=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--all", action="store_true")
    parser.add_argument("--analysis", action="store_true")
    parser.add_argument("--visualization", action="store_true")
    parser.add_argument("--root", default="packages/tableflow-bench")
    args = parser.parse_args()
    if not (args.all or args.analysis or args.visualization):
        parser.error("select --all, --analysis, or --visualization")
    root = Path(args.root)
    if args.all or args.analysis:
        download_dabench(root / "analysis/data/raw/DABench")
        download_t2r(root / "analysis/data/raw/TeleTableBench")
    if args.all or args.visualization:
        download_viseval(root / "visualization/data/raw/viseval_dataset")


if __name__ == "__main__":
    main()
