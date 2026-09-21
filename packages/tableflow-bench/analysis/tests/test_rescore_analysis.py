import importlib.util
import json
from pathlib import Path


def test_offline_rescore_preserves_source_and_classifies_legacy_needs_input(tmp_path):
    script = Path(__file__).resolve().parents[2] / "scripts" / "rescore_analysis.py"
    spec = importlib.util.spec_from_file_location("rescore_analysis", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    source = tmp_path / "original" / "analysis" / "dabench" / "our" / "model"
    source.mkdir(parents=True)
    (source / "sample.jsonl").write_text(json.dumps({"id": 1, "label": {"common_answers": [["a", "42"]]}}) + "\n")
    rows = [{"task_id": "1", "trial_index": t, "agent": "our", "model": "model", "prediction": "@a[42]", "exact_match": 1, "failure_type": None} for t in (1, 2, 3)]
    rows_path = source / "results.jsonl"
    rows_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    original_bytes = rows_path.read_bytes()
    for t in (1, 2, 3):
        raw_dir = source / "artifacts" / f"trial-{t}" / "sdk_runs" / "1"
        raw_dir.mkdir(parents=True)
        (raw_dir / "result.json").write_text(json.dumps({"status": "needs_input" if t == 2 else "completed", "answer": "@a[42]"}))
    target = tmp_path / "rescore" / "analysis" / "dabench" / "our" / "model"
    summary = module.rescore_job(source, target)
    assert rows_path.read_bytes() == original_bytes
    assert summary["valid_trials"] == 3 and summary["complete_tasks"] == 1
    assert summary["completed"] == 2
    assert summary["accuracy"] == 2 / 3
    assert summary["new_api_cost_usd"] == 0
