"""One-shot self-check: exercise all three routes + the unified router.

Requires an Anthropic-compatible endpoint configured via env vars:

    export ANTHROPIC_AUTH_TOKEN="<your-key>"
    export ANTHROPIC_BASE_URL="<your-endpoint>"   # e.g. https://api.anthropic.com

Then run:

    conda run -n tableflow python examples/smoke_all.py

Each check prints [OK]/[FAIL] with a short reason. This makes real Claude
calls and will consume tokens. All 7 checks complete in a few minutes.
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

import pandas as pd

from tableflow.core.config import get_api_key


def _make_sample_csv(folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    df = pd.DataFrame(
        {
            "name": ["alice", "bob", "cara", "dan"],
            "region": ["north", "south", "north", "south"],
            "sales": [120, 340, 90, 410],
        }
    )
    path = folder / "sales.csv"
    df.to_csv(path, index=False)
    return path


def _check(label: str, fn) -> bool:
    try:
        fn()
        print(f"[OK]   {label}")
        return True
    except Exception as exc:  # noqa: BLE001 - smoke test surface
        print(f"[FAIL] {label}: {type(exc).__name__}: {exc}")
        return False


def main() -> int:
    if not get_api_key():
        print(
            "No API key found. Create config.py at the repo root and set "
            "DF_API_KEY / DF_API_URL, or export those env vars directly.",
            file=sys.stderr,
        )
        return 2

    work = Path(tempfile.mkdtemp(prefix="tableflow_smoke_"))
    data_folder = work / "data"
    csv_path = _make_sample_csv(data_folder)
    print(f"Sample data: {csv_path}\nWork dir: {work}\n")

    results: list[bool] = []

    def run_extraction():
        from tableflow.extraction import ExtractionEntry

        entry = ExtractionEntry(base_savedir=str(work / "extraction"))
        out = entry.extract(
            question="Return a CSV: name, sales for each row.",
            datasource_specs=[
                {
                    "name": "sales",
                    "type": "csv",
                    "connection_config": {"file_path": str(csv_path)},
                }
            ],
        )
        assert out.get("success"), out.get("error")

    def run_processing():
        from tableflow.processing import ProcessingClaudeSDKEntry, ProcessingTask

        task = ProcessingTask(
            task_id="smoke",
            task_objective="Keep rows with sales >= 100, sort by sales descending. Save gt.csv.",
            input_paths=[csv_path],
            output_dir=work / "processing",
        )
        result = ProcessingClaudeSDKEntry().run_task(task)
        assert result.success, f"selected_attempt={result.selected_attempt}"

    def run_analysis():
        from tableflow.analysis import InsightEntry

        entry = InsightEntry(base_savedir=str(work / "analysis"))
        out = entry.analyze_folder(str(data_folder))
        assert out.get("synthesized_insights") is not None

    def run_system():
        from tableflow import DataFlowSystem

        system = DataFlowSystem(work_dir=str(work / "system"))
        out = system.run(
            "Analyze the sales data in this folder and summarize the trend.",
            {"data_folder": str(data_folder)},
        )
        assert not out.get("error"), out.get("error")

    def run_chain_process_analyze():
        # Multi-stage: processing -> analysis. The router should clean the table,
        # then analyze the processed output folder (auto-passed via context).
        from tableflow import DataFlowSystem

        system = DataFlowSystem(work_dir=str(work / "chain_pa"))
        out = system.run(
            "Clean this CSV (keep sales >= 100, sort by sales desc), then tell me "
            "the trend across regions.",
            {"input_paths": [str(csv_path)]},
        )
        assert not out.get("error"), out.get("error")
        called = [c.get("name") for c in (out.get("tool_calls") or [])]
        assert any("processing" in str(c) for c in called), f"processing not called: {called}"

    def run_chain_full():
        # Full chain: extraction -> processing -> analysis.
        from tableflow import DataFlowSystem

        system = DataFlowSystem(work_dir=str(work / "chain_full"))
        out = system.run(
            "Pull name and sales from the sales datasource, clean it (sales >= 100, "
            "sorted desc), then summarize the trend.",
            {
                "question": "name and sales for each row",
                "datasource_specs": [
                    {"name": "sales", "type": "csv",
                     "connection_config": {"file_path": str(csv_path)}}
                ],
            },
        )
        assert not out.get("error"), out.get("error")

    def run_batch_parallel():
        import asyncio
        from tableflow import DataFlowSystem

        system = DataFlowSystem(work_dir=str(work / "batch"))
        tasks = [
            {"task": "Analyze the sales data and summarize the trend.",
             "inputs": {"data_folder": str(data_folder)}},
            {"task": "Analyze the sales data and report the top region.",
             "inputs": {"data_folder": str(data_folder)}},
        ]
        out = asyncio.run(system.run_batch(tasks, max_concurrency=2))
        assert len(out) == 2, out
        assert all(not r.get("error") for r in out), [r.get("error") for r in out]

    results.append(_check("extraction route", run_extraction))
    results.append(_check("processing route", run_processing))
    results.append(_check("analysis route", run_analysis))
    results.append(_check("router: single stage", run_system))
    results.append(_check("router: processing -> analysis chain", run_chain_process_analyze))
    results.append(_check("router: extraction -> processing -> analysis chain", run_chain_full))
    results.append(_check("batch parallel (run_batch)", run_batch_parallel))

    passed = sum(results)
    print(f"\n{passed}/{len(results)} checks passed.")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
