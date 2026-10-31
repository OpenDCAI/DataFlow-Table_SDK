import hashlib
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / "experiments/bird_interact"))
import revise_response_transport as revision
from runtime_common import append, events, read, write


def fixture(tmp_path, monkeypatch, *, stop=None):
    run = tmp_path / "run"
    staged = tmp_path / "staged"
    source = tmp_path / "source"
    staged.mkdir()
    source.mkdir()
    (source / "fixed.py").write_text("# frozen extraction source\n")
    write(source / "freeze_hashes.json", {"fixed.py": revision.digest(source / "fixed.py")})
    files = {}
    for name in revision.FILES:
        (run / "runtime").mkdir(parents=True, exist_ok=True)
        (run / "runtime" / name).write_text("# old transport\n")
        (staged / name).write_text("# new transport " + name + "\n")
        files[str(Path("runtime") / name)] = revision.digest(run / "runtime" / name)
    config = {"source_root": str(source), "workers": 2, "model_step_limit": 20,
              "model": "same-model", "observed_stop_usd": 100}
    write(run / "runtime.json", config)
    write(run / "runtime_hashes.json", files)
    (run / "coordinator.lock").write_text("100")
    output = run / "runtime_revisions" / revision.REVISION
    write(output / "plan.json", {"coordinator_pid": 100, "replacement_sha256": {
        name: revision.digest(staged / name) for name in revision.FILES}})
    write(output / "drain.json", {"task_processes": []})
    write(output / "original/runtime.json", config)
    if stop:
        write(run / "dispatch-stop.json", {"reason": stop})
    folder = run / "trials/current/a/attempt-01"
    record = {"task_id": "a", "error_class": "agent_failure", "error": "wrong SQL",
              "phase1_passed": False, "phase2_passed": False, "total_reward": 0,
              "metadata": {"arm": "current"}}
    write(folder / "record.json", record)
    monkeypatch.setattr(revision, "__file__", str(staged / "revise.py"))
    monkeypatch.setattr(revision, "live", lambda pid: False)
    monkeypatch.setattr(revision, "task_processes", lambda path: [])
    monkeypatch.setattr(revision.subprocess, "check_output", lambda *args, **kwargs: "")
    return run, output, folder, config


def test_drained_revision_preserves_wrong_outcome_source_and_budgets(tmp_path, monkeypatch):
    run, output, folder, config = fixture(tmp_path, monkeypatch)
    original = (folder / "record.json").read_bytes()
    revision.deploy(run)
    assert (folder / "record.json").read_bytes() == original
    record = events(run / "records.jsonl")[0]["record"]
    assert record["error_class"] == "agent_failure" and not record["phase1_passed"]
    revised = read(run / "runtime.json")
    assert all(revised[key] == value for key, value in config.items())
    assert revised["capture_model_responses"] and revised["detect_incomplete_responses"]
    assert not (run / "coordinator.lock").exists()
    assert read(output / "deployment.json")["model_calls_during_deployment"] == 0
    revision.validate_hashes(run, read(run / "runtime_hashes.json"))


def test_auth_stop_cannot_be_resolved_as_transport_maintenance(tmp_path, monkeypatch):
    run, output, _, config = fixture(tmp_path, monkeypatch, stop="provider_auth_or_quota")
    with pytest.raises(ValueError, match="cannot be bypassed"):
        revision.deploy(run, resolve_three_infra=True)
    assert read(run / "runtime.json") == config and (run / "coordinator.lock").exists()
    assert not (output / "deployment.json").exists()


def test_circuit_stop_requires_explicit_resolution_and_preserves_raw_record(tmp_path, monkeypatch):
    run, output, folder, _ = fixture(tmp_path, monkeypatch, stop="three_consecutive_infrastructure_failures")
    value = read(folder / "record.json")
    value["error"] = "ModelBudgetExceeded: Run stopped before upstream dispatch."
    write(folder / "record.json", value)
    original = (folder / "record.json").read_bytes()
    with pytest.raises(ValueError, match="cannot be bypassed"):
        revision.deploy(run)
    revision.deploy(run, resolve_three_infra=True)
    assert (folder / "record.json").read_bytes() == original
    canonical = events(run / "records.jsonl")[0]["record"]
    assert canonical["error_class"] == "infra_failure"
    assert canonical["metadata"]["classification_audit"]["original_record_sha256"] == hashlib.sha256(original).hexdigest()
    assert (output / "resolved-dispatch-stop.json").is_file()


def test_unclosed_request_prevents_runtime_activation(tmp_path, monkeypatch):
    run, output, folder, config = fixture(tmp_path, monkeypatch)
    append(folder / "agent/starts.jsonl", {"attempt_id": "unclosed"})
    with pytest.raises(ValueError, match="lack terminal"):
        revision.deploy(run)
    assert read(run / "runtime.json") == config and not (output / "deployment.json").exists()


def test_live_worker_prevents_deployment(tmp_path, monkeypatch):
    run, output, _, config = fixture(tmp_path, monkeypatch)
    write(output / "drain.json", {"task_processes": [{"pid": 200}]})
    monkeypatch.setattr(revision, "live", lambda pid: pid == 200)
    with pytest.raises(ValueError, match="still live"):
        revision.deploy(run)
    assert read(run / "runtime.json") == config


def test_network_trial_changes_only_transport_config_and_keeps_outcomes(tmp_path, monkeypatch):
    run, output, folder, config = fixture(tmp_path, monkeypatch)
    plan = read(output / 'plan.json')
    plan['proposed_simulator_network_device'] = 'eth3'
    write(output / 'plan.json', plan)
    before = (folder / 'record.json').read_bytes()
    revision.deploy(run)
    updated = read(run / 'runtime.json')
    assert updated['simulator_network_device'] == 'eth3'
    assert all(updated[key] == value for key, value in config.items())
    assert (folder / 'record.json').read_bytes() == before
    assert not events(run / 'records.jsonl')[0]['record']['phase1_passed']


def test_terminal_deployment_does_not_require_recreating_a_stale_lock(tmp_path, monkeypatch):
    run, output, _, _ = fixture(tmp_path, monkeypatch)
    plan = read(output / 'plan.json')
    plan['started_from_terminal_stop'] = True
    write(output / 'plan.json', plan)
    (run / 'coordinator.lock').unlink()
    revision.deploy(run)
    assert (output / 'deployment.json').is_file()
