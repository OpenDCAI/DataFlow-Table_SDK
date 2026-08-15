"""Run the complete primary module matrix after datasets are present."""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-root", default="packages/tableflow-bench")
    parser.add_argument("--output-root", default="runs")
    parser.add_argument("--concurrency", type=int, default=16)
    parser.add_argument("--skip-download", action="store_true")
    args = parser.parse_args()
    root = Path(args.data_root)
    if not args.skip_download:
        subprocess.run([sys.executable, "packages/tableflow-bench/scripts/download_benchmarks.py", "--all", "--root", str(root)], check=True)
    # Fail before spending API budget if a pinned archive or directory is
    # incomplete. The standalone runners still own task-level failures.
    from tableflow_bench.analysis.preflight import validate_downloads as validate_analysis
    from tableflow_bench.visualization.preflight import validate_downloads as validate_visualization
    print({"analysis_data": validate_analysis(root / "analysis/data"), "visualization_data": validate_visualization(root / "visualization/data")}, flush=True)
    jobs = []
    for agent in ("our", "claude", "codex"):
        for benchmark in ("dabench", "t2rbench"):
            command = [sys.executable, "-m", "tableflow_bench.analysis.runner", "--agent", agent, "--benchmark", benchmark, "--data-root", str(root / "analysis/data/raw"), "--output-root", str(Path(args.output_root) / "analysis"), "--model", "claude-sonnet-5", "--concurrency", str(args.concurrency)]
            jobs.append(subprocess.Popen(command))
        command = [sys.executable, "-m", "tableflow_bench.visualization.runner", "--agent", agent, "--data-root", str(root / "visualization/data/raw"), "--output-root", str(Path(args.output_root) / "visualization"), "--model", "claude-sonnet-5", "--concurrency", str(args.concurrency)]
        jobs.append(subprocess.Popen(command))
    codes = [job.wait() for job in jobs]
    subprocess.run([sys.executable, "packages/tableflow-bench/scripts/make_report.py", "--runs", args.output_root, "--output", str(Path(args.output_root) / "benchmark_report.md")], check=True)
    raise SystemExit(max(codes, default=0))


if __name__ == "__main__":
    main()
