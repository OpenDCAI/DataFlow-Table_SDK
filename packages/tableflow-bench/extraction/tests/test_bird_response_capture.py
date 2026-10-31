import hashlib
import json
from pathlib import Path
import sys

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / "experiments/bird_interact"))
from runtime_common import (AccountedTransport, UpstreamIncompleteResponse, audit, events,
                            diagnostic_transport_options, incomplete_generation_placeholder, response_evidence)


def reply(body):
    response = requests.Response()
    response.status_code = 200
    response.encoding = "utf-8"
    response.headers["content-type"] = "application/json"
    response._content = json.dumps(body).encode()
    return response


def test_capture_is_opt_in_and_does_not_change_response_or_accounting(tmp_path):
    body = {"choices": [{"finish_reason": "tool_calls", "message": {
        "content": None, "tool_calls": [{"function": {"name": "get_schema", "arguments": "{}"}}]}}],
        "usage": {"prompt_tokens": 12, "completion_tokens": 20}}
    transport = AccountedTransport(tmp_path / "agent", tmp_path, "https://invalid", "test-secret",
                                  "agent", 1, "task", "current", capture_responses=True)
    calls = []
    original = reply(body)
    transport.original_request = lambda *args, **kwargs: calls.append(kwargs) or original
    response = transport.call({"model": "test"})
    assert response is original and response.json() == body and len(calls) == 1
    receipt = events(tmp_path / "agent/receipts.jsonl")[0]
    evidence_path = tmp_path / "agent" / receipt["response_snapshot"]
    evidence = json.loads(evidence_path.read_text())
    assert receipt["response_snapshot_sha256"] == hashlib.sha256(evidence_path.read_bytes()).hexdigest()
    assert evidence["choices"][0]["finish_reason"] == "tool_calls"
    assert evidence["choices"][0]["tool_calls"] == 1
    assert evidence["choices"][0]["content_type"] == "NoneType"
    assert audit(tmp_path)["starts"] == audit(tmp_path)["receipts"] == 1
    assert audit(tmp_path)["unknown_usage"] == 0


def test_default_does_not_enable_new_capture_in_existing_runtimes(tmp_path):
    transport = AccountedTransport(tmp_path / "agent", tmp_path, "https://invalid", "test-secret",
                                  "agent", 1, "task", "current")
    transport.original_request = lambda *args, **kwargs: reply({"choices": [], "usage": {"prompt_tokens": 1}})
    transport.call({"model": "test"})
    assert "response_snapshot" not in events(tmp_path / "agent/receipts.jsonl")[0]
    assert not (tmp_path / "agent/responses").exists()


def test_capture_redacts_credentials_and_bounds_storage():
    response = reply({})
    raw = ('Bearer abc-private sk-example_secret exact-private-key ' + 'x' * 260000).encode()
    evidence = response_evidence(response, {}, raw, key="exact-private-key")
    assert evidence["original_wire_body_sha256"] == hashlib.sha256(raw).hexdigest()
    assert evidence["saved_text_truncated"]
    assert len(evidence["redacted_wire_text"]) == 256000
    for secret in ("abc-private", "sk-example_secret", "exact-private-key"):
        assert secret not in evidence["redacted_wire_text"]
    assert not evidence["request_headers_captured"]


def test_capture_io_error_does_not_retry_a_billed_call(tmp_path, monkeypatch):
    import runtime_common
    transport = AccountedTransport(tmp_path / "agent", tmp_path, "https://invalid", "test-secret",
                                  "agent", 1, "task", "current", capture_responses=True)
    calls = []
    transport.original_request = lambda *args, **kwargs: calls.append(True) or reply(
        {"choices": [], "usage": {"prompt_tokens": 2}})
    original_write = runtime_common.write
    def fail_capture(path, value):
        if Path(path).parent.name == "responses":
            raise OSError("disk unavailable")
        return original_write(path, value)
    monkeypatch.setattr(runtime_common, "write", fail_capture)
    with pytest.raises(OSError, match="disk unavailable"):
        transport.call({"model": "test"})
    assert len(calls) == 1
    receipt = events(tmp_path / "agent/receipts.jsonl")[0]
    assert receipt["error_type"] == "OSError"
    assert receipt["http_status"] == 200
    assert receipt["usage_known"] and receipt["usage"]["prompt_tokens"] == 2


PLACEHOLDER = "\u672c\u6b21\u54cd\u5e94\u672a\u80fd\u5b8c\u6574\u751f\u6210\uff0c\u8bf7\u91cd\u8bd5\u3002"


def test_exact_placeholder_fails_once_with_known_billed_usage(tmp_path):
    body = {"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": PLACEHOLDER}}],
            "usage": {"prompt_tokens": 1550, "completion_tokens": 20}}
    transport = AccountedTransport(tmp_path / "agent", tmp_path, "https://invalid", "test-secret",
        "agent", 20, "task", "current", capture_responses=True, detect_incomplete_responses=True)
    calls = []
    transport.original_request = lambda *args, **kwargs: calls.append(True) or reply(body)
    with pytest.raises(UpstreamIncompleteResponse):
        transport.call({"model": "test"})
    assert len(calls) == 1
    receipt = events(tmp_path / "agent/receipts.jsonl")[0]
    assert receipt["http_status"] == 200 and receipt["usage_known"]
    assert receipt["usage"]["completion_tokens"] == 20
    assert receipt["upstream_completion_failure"] == "exact_incomplete_generation_placeholder"
    assert receipt["response_snapshot"]
    assert audit(tmp_path)["http_errors"] == 0
    assert audit(tmp_path)["completion_errors"] == 1


def test_simulator_placeholder_blocks_further_agent_calls(tmp_path):
    from agent_job import require_simulator_healthy
    from runtime_common import append
    append(tmp_path / "simulator/starts.jsonl", {"attempt_id": "one"})
    append(tmp_path / "simulator/receipts.jsonl", {
        "attempt_id": "one", "usage_known": True, "http_status": 200,
        "error_type": "UpstreamIncompleteResponse", "usage": {"prompt_tokens": 1550, "completion_tokens": 20}})
    with pytest.raises(RuntimeError, match="simulator transport failed"):
        require_simulator_healthy(tmp_path)


@pytest.mark.parametrize("message,finish", [
    ({"role": "assistant", "content": "Please retry the SQL with a corrected identifier."}, "stop"),
    ({"role": "assistant", "content": '{"action":"ask_user","arguments":{"text":"' + PLACEHOLDER + '"}}'}, "stop"),
    ({"role": "assistant", "content": PLACEHOLDER, "tool_calls": [{"id": "legitimate-call"}]}, "stop"),
    ({"role": "assistant", "content": PLACEHOLDER}, "length"),
])
def test_placeholder_rule_does_not_classify_general_model_output(message, finish):
    assert not incomplete_generation_placeholder({"choices": [{"message": message, "finish_reason": finish}]})


def test_transport_options_are_shared_and_default_off():
    assert diagnostic_transport_options({}) == {"capture_responses": False, "detect_incomplete_responses": False}
    assert diagnostic_transport_options({"capture_model_responses": True, "detect_incomplete_responses": True}) == {
        "capture_responses": True, "detect_incomplete_responses": True}
    with pytest.raises(ValueError, match="boolean"):
        diagnostic_transport_options({"detect_incomplete_responses": "false"})


def test_old_service_cannot_be_silently_reused_when_guard_is_enabled(tmp_path, monkeypatch):
    import run_comparison as coordinator
    from runtime_common import write
    monkeypatch.setenv("BIRD_API_BASE", "https://new.invalid/v1")
    monkeypatch.setattr(coordinator.runpy, "run_path", lambda *args: None)
    monkeypatch.setattr(coordinator, "healthy", lambda port: True)
    write(tmp_path / "runtime.json", {"capture_model_responses": True, "detect_incomplete_responses": True})
    class Health:
        def json(self):
            return {"worker": 1, "run_root": coordinator.linux(tmp_path), "gateway_host": "new.invalid"}
    monkeypatch.setattr(coordinator.requests, "get", lambda *args, **kwargs: Health())
    with pytest.raises(ValueError, match="already used"):
        coordinator.start_service(tmp_path, 1, 6600)


@pytest.mark.parametrize("headers_arrive", [True, False])
def test_failed_request_identifies_header_vs_body_wait_without_retry(tmp_path, headers_arrive):
    transport = AccountedTransport(tmp_path / "agent", tmp_path, "https://invalid", "test-secret",
                                  "agent", 1, "task", "current", capture_responses=True)
    calls = []
    def incomplete(*args, **kwargs):
        calls.append(True)
        if headers_arrive:
            result = reply({})
            result.headers["x-request-id"] = "opaque-request-id"
            kwargs["hooks"]["response"](result)
        raise requests.ReadTimeout("test")
    transport.original_request = incomplete
    with pytest.raises(requests.ReadTimeout):
        transport.call({"model": "test"})
    receipt = events(tmp_path / "agent/receipts.jsonl")[0]
    assert receipt["response_headers_received"] is headers_arrive
    assert len(calls) == 1 and not receipt["usage_known"]
    if headers_arrive:
        header = events(tmp_path / "agent/headers.jsonl")[0]
        assert header["attempt_id"] == receipt["attempt_id"]
        assert header["request_id"] == "opaque-request-id"
        assert audit(tmp_path)["completion_errors"] == 1
    else:
        assert not (tmp_path / "agent/headers.jsonl").exists()
        assert audit(tmp_path)["http_errors"] == 1


def test_external_circuit_stop_is_not_task_step_exhaustion():
    from agent_job import classify_failure
    good = {'http_errors': 0, 'unknown_usage': 0, 'unclosed': 0, 'completion_errors': 0}
    cap = {'error_class': 'agent_failure', 'error': 'Shared model request budget exhausted before dispatch.'}
    external = {'error_class': 'agent_failure', 'error': 'Run stopped before upstream dispatch.'}
    assert classify_failure(cap, good, run_stop_active=True) == 'agent_failure'
    assert classify_failure(external, good, run_stop_active=True) == 'infra_failure'
    assert classify_failure(external, good, run_stop_active=False) == 'agent_failure'
    assert classify_failure(cap, {**good, 'completion_errors': 1}) == 'infra_failure'
