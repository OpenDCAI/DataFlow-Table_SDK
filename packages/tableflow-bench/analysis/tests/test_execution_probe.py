import importlib.util
import json
from pathlib import Path
import urllib.error

import pytest


def module():
    script = Path(__file__).resolve().parents[2] / "scripts" / "dabench_execution_probe.py"
    spec = importlib.util.spec_from_file_location("execution_probe", script)
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    return probe


def rows(probe, agent="our"):
    return [{"task_id": str(task), "trial_index": trial, "exact_match": 0 if agent == "our" else 1,
             "answer_accuracy": 0 if agent == "our" else 1, "score_status": "scored",
             "scoring_version": probe.SCORING_VERSION, "evaluation_protocol": probe.EVALUATION_PROTOCOL,
             "agent": agent, "model": probe.MODEL, "duration_ms": 1000}
            for task in range(5) for trial in (1, 2, 3)]


def test_selection_uses_complete_scored_errors_and_is_order_independent():
    probe = module()
    source = rows(probe)
    source[0]["exact_match"] = 1
    source[3]["failure_type"] = "output_parse_error"
    source[6]["score_status"] = "unscorable_label"
    selected, count = probe.select_errors(source, size=2)
    assert set(selected) == {"3", "4"} and count == 2
    assert probe.select_errors(source[::-1], size=2)[0] == selected
    with pytest.raises(ValueError, match="eligible"):
        probe.select_errors(source, size=3)


def test_prepare_is_frozen_and_does_not_choose_by_competitor_success(tmp_path):
    probe = module()
    source, output = tmp_path / "source", tmp_path / "probe"
    for agent in ("our", "claude", "codex"):
        directory = source / "analysis" / "dabench" / agent / probe.MODEL
        directory.mkdir(parents=True)
        probe.write_jsonl(directory / "results.jsonl", rows(probe, agent))
    manifest, baselines = probe.prepare(source, output, size=2)
    assert manifest["trials"] == 1 and manifest["concurrency"] == 50
    assert len(baselines["codex"]) == 6
    assert probe.prepare(source, output, size=2)[0] == manifest
    summary = probe.summarize(output, baselines)
    assert summary["new_trials"] == 0 and not summary["complete"]
    assert summary["historical"]["claude"]["aggregate"]["accuracy"] == 1
    assert "exceeds_historical_mean" not in summary
    with pytest.raises(ValueError, match="differs"):
        probe.prepare(source, output, size=3)
    selected = manifest["selected_ids"]
    fresh = [{**r, "trial_index": 1, "exact_match": 1, "answer_accuracy": 1}
             for r in baselines["our"] if r["trial_index"] == 1]
    results = output / "analysis" / "dabench" / "our" / probe.MODEL / "results.jsonl"
    results.parent.mkdir(parents=True)
    probe.write_jsonl(results, fresh[:1])
    assert "exceeds_historical_mean" not in probe.summarize(output, baselines)
    probe.write_jsonl(results, fresh)
    summary = probe.summarize(output, baselines)
    assert summary["complete"] and not summary["exceeds_historical_mean"]["claude"]
    assert len(selected) == 2


def test_preflight_401_does_not_expose_credentials(monkeypatch):
    probe = module()
    monkeypatch.setenv("TABLE_API_URL", "https://example.invalid")
    monkeypatch.setenv("TABLE_API_KEY", "secret-for-test")

    def reject(*args, **kwargs):
        raise urllib.error.HTTPError("https://example.invalid", 401, "secret-for-test", {}, None)

    monkeypatch.setattr(probe.urllib.request, "urlopen", reject)
    status = probe.preflight()
    assert not status["ready"] and status["status"] == 401
    assert "secret-for-test" not in json.dumps(status)


def test_gateway_prefers_zcloud_and_pins_identity(monkeypatch, tmp_path):
    probe = module()
    monkeypatch.setenv("ZCLOUD_API_URL", "https://zcloud.invalid/v1")
    monkeypatch.setenv("ZCLOUD_API_KEY", "zcloud-test-secret")
    monkeypatch.setenv("ONEAPI_API_URL", "https://oneapi.invalid")
    monkeypatch.setenv("OPENAI_API_KEY", "oneapi-test-secret")
    calls = []
    def ready(api, wire_model):
        calls.append(wire_model)
        return {"ready": True, "status": 200}
    monkeypatch.setattr(probe, "preflight", ready)
    identity = probe.choose_gateway(tmp_path)
    assert identity["gateway"] == "zcloud" and calls == [probe.MODEL]
    assert probe.os.environ["TABLE_API_KEY"] == "zcloud-test-secret"
    assert "test-secret" not in (tmp_path / "gateway_manifest.json").read_text()
    monkeypatch.setattr(probe, "preflight", lambda *args: {"ready": False, "status": 503})
    with pytest.raises(RuntimeError, match="no authorized gateway"):
        probe.choose_gateway(tmp_path)


def test_gateway_falls_back_to_oneapi_alias(monkeypatch, tmp_path):
    probe = module()
    monkeypatch.setenv("ZCLOUD_API_URL", "https://zcloud.invalid/v1")
    monkeypatch.setenv("ZCLOUD_API_KEY", "zcloud-test-secret")
    monkeypatch.setenv("ONEAPI_API_URL", "https://oneapi.invalid/v1/chat/completions")
    monkeypatch.setenv("OPENAI_API_KEY", "oneapi-test-secret")
    monkeypatch.setattr(probe, "preflight", lambda api, model: {"ready": model == "Claude Sonnet 5"})
    identity = probe.choose_gateway(tmp_path)
    assert identity["gateway"] == "oneapi"
    assert probe.os.environ["OPENAI_TARGET_MODEL"] == "Claude Sonnet 5"
    assert probe.os.environ["TABLE_API_URL"] == "https://oneapi.invalid/v1"
