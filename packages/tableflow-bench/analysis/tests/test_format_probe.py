import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest


def load_probe(monkeypatch):
    scripts = Path(__file__).resolve().parents[2] / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    spec = importlib.util.spec_from_file_location("format_probe", scripts / "dabench_format_probe.py")
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    return probe


def test_new_cohort_is_frozen_disjoint_and_scored_before_selection(monkeypatch, tmp_path):
    probe = load_probe(monkeypatch)
    tasks = [{"id": index, "label": {"common_answers": [["value", "1"]]}} for index in range(110)]
    monkeypatch.setattr(probe, "load_dabench", lambda root: tasks)
    monkeypatch.setattr(probe, "legacy_scorer", lambda: (None, "frozen-hash"))
    source, previous, output = tmp_path / "source", tmp_path / "previous", tmp_path / "output"
    previous.mkdir()
    probe.write_jsonl(previous / "selected_tasks.jsonl", [{"id": index} for index in range(50)])
    previous_rows = []
    for agent in ("our", "claude", "codex"):
        folder = source / "analysis/dabench" / agent / probe.MODEL
        folder.mkdir(parents=True)
        rows = [{"task_id": str(task["id"]), "trial_index": trial, "prediction": "@value[0]", "exact_match": 0,
                 "scoring_version": "analysis-v2-named-answers", "model": probe.MODEL, "valid_trial": True}
                for task in tasks for trial in (1, 2, 3)]
        probe.write_jsonl(folder / "results.jsonl", rows)
        if agent == "our":
            previous_rows = [r for r in rows if int(r["task_id"]) < 50 and r["trial_index"] == 1]
    path = previous / "analysis/dabench/our" / probe.MODEL
    path.mkdir(parents=True)
    probe.write_jsonl(path / "results.jsonl", previous_rows)
    manifest, _ = probe.prepare(source, previous, output)
    assert manifest["eligible_holdout_tasks"] == 60
    assert len(manifest["cohorts"]["holdout50"]) == 50
    assert not set(manifest["cohorts"]["holdout50"]) & set(manifest["cohorts"]["repeat50"])
    assert probe.prepare(source, previous, output)[0] == manifest
    probe.write_jsonl(output / "holdout50/selected_tasks.jsonl", [{"id": "1"}])
    with pytest.raises(ValueError, match="sample changed"):
        probe.prepare(source, previous, output)


def test_gateway_accounting_keeps_usage_not_credentials_or_prompts(monkeypatch, tmp_path):
    probe = load_probe(monkeypatch)
    monkeypatch.setenv("TABLEFLOW_PROXY_OPENAI_API_BASE", "https://example.invalid/v1")
    fake = SimpleNamespace(status_code=200, json=lambda: {"model": "claude-sonnet-5", "usage": {"prompt_tokens": 10, "cost": 0.001, "unknown_secret": "secret"}})
    def post(*args, **kwargs):
        return fake
    monkeypatch.setattr(probe.requests, "post", post)
    path = tmp_path / "usage.jsonl"
    with probe.gateway_accounting(path):
        assert probe.requests.post("https://example.invalid/v1/chat/completions", headers={"Authorization": "secret"}, json={"messages": ["private"]}) is fake
    assert probe.requests.post is post
    text = path.read_text()
    assert "private" not in text and "secret" not in text
    row = json.loads(text)
    assert row["usage"]["cost"] == 0.001 and row["usage"]["prompt_tokens"] == 10


def test_rescore_uses_predictions_not_gold_to_rewrite_answers(monkeypatch):
    probe = load_probe(monkeypatch)
    rows = [{"task_id": "1", "prediction": '@kind["Yes"]', "scoring_version": "old", "exact_match": 0}]
    tasks = {"1": {"label": {"common_answers": [["kind", '"Yes"']]}}}
    fixed = probe.rescore(rows, tasks)
    assert fixed[0]["exact_match"] == 1 and fixed[0]["prediction"] == rows[0]["prediction"]
    assert fixed[0]["source_exact_match"] == 0 and rows[0]["exact_match"] == 0
    tasks["1"]["label"]["common_answers"][0][1] = '"No"'
    assert probe.rescore(rows, tasks)[0]["exact_match"] == 0
