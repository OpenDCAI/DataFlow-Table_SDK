import importlib.util
import json
from pathlib import Path

import pytest


def probe(monkeypatch):
    scripts = Path(__file__).resolve().parents[2] / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    spec = importlib.util.spec_from_file_location("quality_probe", scripts / "t2r_quality_probe.py")
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    return module


def test_quality_counts_do_not_call_checks_factual_accuracy(monkeypatch, tmp_path):
    module = probe(monkeypatch)
    for task, audit in (("one", {"repair_status": "returned", "before": {"checked_claims": 1, "issues": [{"type": "claim"}]},
                                "after": {"status": "registered_checks_passed", "checked_claims": 2, "issues": []}}), ("two", {})):
        p = tmp_path / "artifacts/trial-1/sdk_runs" / task
        p.mkdir(parents=True)
        (p / "result.json").write_text(json.dumps({"_meta": {"artifacts": {"quality_audit": audit}}}))
    stats = module.quality_statistics(tmp_path)
    assert stats["audited_tasks"] == 1 and stats["passed_after"] == 1
    assert stats["repair_status"] == {"returned": 1, "not_reached": 1}
    assert "not independent factual accuracy" in stats["limitation"]


def test_archive_records_hashes_and_refuses_overwrite_or_incomplete(monkeypatch, tmp_path):
    module = probe(monkeypatch)
    (tmp_path / "summary.json").write_text(json.dumps({"complete": False}))
    with pytest.raises(ValueError, match="incomplete"):
        module.archive(tmp_path, {"code_hashes": {}})
    (tmp_path / "summary.json").write_text(json.dumps({"complete": True}))
    (tmp_path / "launch.json").write_text(json.dumps({"code_commit": "fixture"}))
    (tmp_path / "report.md").write_text("frozen report")
    module.archive(tmp_path, {"code_hashes": {}})
    manifest = json.loads((tmp_path / "archive_manifest.json").read_text())
    assert manifest["status"] == "complete_paused_before_efficiency"
    assert manifest["files"]["report.md"]["sha256"] == module.digest(tmp_path / "report.md")
    with pytest.raises(ValueError, match="already exists"):
        module.archive(tmp_path, {"code_hashes": {}})
