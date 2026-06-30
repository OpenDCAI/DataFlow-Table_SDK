"""Minimal end-to-end example for the DataFlow unified system.

Requires claude-agent-sdk installed and an Anthropic-compatible endpoint
configured via env vars (DF_API_KEY / DF_API_URL). See the project README.

Run:
    python examples/minimal/run_system.py
"""

from __future__ import annotations

from pathlib import Path

from tableflow import DataFlowSystem


def main() -> None:
    here = Path(__file__).resolve().parent
    system = DataFlowSystem(work_dir="./dataflow_runs")

    # The router inspects the task and decides which stages to run. With only a
    # CSV and a processing-style objective, it routes to the processing stage.
    result = system.run(
        task=(
            "Read input.csv and keep only rows with score >= 5, "
            "sorted by score descending. Save as gt.csv."
        ),
        inputs={"input_paths": [str(here / "input.csv")]},
    )

    print("Final text:\n", result.get("final_text"))
    print("Products:", result.get("products"))


if __name__ == "__main__":
    main()
