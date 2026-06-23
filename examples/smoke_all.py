"""One-shot self-check: exercise all three routes + the unified router.

Prerequisite: copy config.example.py to config.py and fill in API_KEY / API_URL
(or export DF_API_KEY / DF_API_URL). Then:

    conda run -n tableflow python examples/smoke_all.py

Each stage prints OK/FAIL with a short reason. This makes real Claude calls and
will consume tokens. It is intentionally minimal.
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
            "No API key found. Copy config.example.py to config.py and fill in "
            "API_KEY/API_URL, or export DF_API_KEY / DF_API_URL.",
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

    results.append(_check("extraction route", run_extraction))
    results.append(_check("processing route", run_processing))
    results.append(_check("analysis route", run_analysis))
    results.append(_check("unified system router", run_system))

    passed = sum(results)
    print(f"\n{passed}/{len(results)} checks passed.")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
