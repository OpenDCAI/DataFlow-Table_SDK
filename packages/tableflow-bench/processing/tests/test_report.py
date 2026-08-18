from __future__ import annotations

import json
from pathlib import Path

from tableflow_bench.processing.report import build_report


def test_report_uses_official_exact_accuracy_and_keeps_chinese_utf8(tmp_path: Path) -> None:
    backend = tmp_path / "our"
    backend.mkdir()
    record = {
        "task_uid": "Template/01_01",
        "status": "completed",
        "latency_sec": 12.5,
        "usage": {"input_tokens": 100, "output_tokens": 20},
    }
    (backend / "results.jsonl").write_text(json.dumps(record) + "\n", encoding="utf-8")
    manifest = {"task_count": 3, "workers": 3, "max_infra_attempts": 3}
    (backend / "run_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    score_dir = backend / "scores"
    score_dir.mkdir()
    score = {
        "overall_non_visual": {"accuracy": 1.0, "correct_tasks": 1, "task_count": 1},
        "categories": {"Template": {"accuracy": 1.0, "correct_tasks": 1, "task_count": 1}},
        "scores": [{"accuracy": 1.0, "error_message": ""}],
    }
    (score_dir / "official_non_visual.json").write_text(json.dumps(score), encoding="utf-8")
    output = tmp_path / "report.md"

    text = build_report(run_root=tmp_path, output_path=output, model="openai/gpt-oss-120b")

    assert "Processing 模块" in text
    assert "100.00% (1/1)" in text
    assert "抽取 3 个非可视任务" in text
    assert "最多尝试 3 次" in text
    assert "乱码" not in text
    assert output.read_text(encoding="utf-8") == text
