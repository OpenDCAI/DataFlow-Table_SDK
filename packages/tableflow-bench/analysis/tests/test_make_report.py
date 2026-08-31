import importlib.util
from pathlib import Path


def _report_module():
    script = Path(__file__).resolve().parents[2] / "scripts" / "make_report.py"
    spec = importlib.util.spec_from_file_location("tableflow_bench_make_report", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_summary_paths_skip_nested_task_artifacts(tmp_path):
    matrix_summary = tmp_path / "analysis" / "dabench" / "our" / "model" / "summary.json"
    matrix_summary.parent.mkdir(parents=True)
    matrix_summary.write_text("{}", encoding="utf-8")
    artifact_summary = matrix_summary.parent / "artifacts" / "task-1" / "summary.json"
    artifact_summary.parent.mkdir(parents=True)
    artifact_summary.write_text("{}", encoding="utf-8")

    assert _report_module().summary_paths(tmp_path) == [matrix_summary]
