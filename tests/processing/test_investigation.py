from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import pytest
from mcp.types import CallToolRequestParams, ListToolsRequest
from openpyxl import Workbook

from tableflow.processing.runtime.investigation import BashBackend, InvestigationSession
import tableflow.processing.runtime.investigation as investigation_runtime
from tableflow.processing.tools.processing_tools import build_processing_mcp_server
from tableflow.processing.tools.observation_transport import ObservationTransport


def _make_workbook(folder):
    folder.mkdir(parents=True, exist_ok=True)
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Model"
    sheet.append(["Item", "Amount", "Double"])
    for index in range(1, 9):
        sheet.append([f"item-{index}", index, f"=B{index + 1}*2"])
    path = folder / "input.xlsx"
    workbook.save(path)
    workbook.close()
    return path


def test_python_investigation_uses_shared_facts_without_candidate_or_excel(tmp_path):
    workspace = tmp_path / "input"
    _make_workbook(workspace)
    session = InvestigationSession(
        workspace,
        private_root=tmp_path / "private",
        max_calls=2,
    )
    code = """
from tableflow_investigation import inputs, facts
print(sorted(inputs))
snapshot = facts.range(file='input.xlsx', sheet='Model', a1='A1:F8', fields=['value', 'formula', 'calculation', 'format'])
print(snapshot['query_chunks'], len(snapshot['cells']), snapshot['version_status'])
"""
    result = session.run(code=code, timeout_seconds=20)
    assert result["ok"] is True
    receipt = result["receipt"]
    assert receipt["status"] == "completed"
    assert receipt["investigation_budget"] == {
        "max_calls": 2,
        "calls_used": 1,
        "calls_remaining": 1,
    }
    assert receipt["candidate_created"] is False
    assert receipt["excel_started"] is False
    assert receipt["candidate_slot_consumed"] is False
    assert receipt["input_files"] == ["input.xlsx"]
    assert "input.xlsx" in receipt["stdout"]
    assert "2 48 stable" in receipt["stdout"]
    assert receipt["source_version"] == "workbench"
    assert receipt["facts_service_stopped"] is True


def test_session_scratch_persists_across_calls_but_not_across_sessions(tmp_path):
    workspace = tmp_path / "input"
    _make_workbook(workspace)
    first_session = InvestigationSession(
        workspace,
        private_root=tmp_path / "private",
    )
    first = first_session.run(
        code=(
            "from tableflow_investigation import scratch; "
            "(scratch / 'saved.txt').write_text('persisted', encoding='utf-8')"
        ),
        timeout_seconds=20,
    )
    second = first_session.run(
        code=(
            "from tableflow_investigation import scratch; "
            "print((scratch / 'saved.txt').read_text(encoding='utf-8'))"
        ),
        timeout_seconds=20,
    )
    other_session = InvestigationSession(
        workspace,
        private_root=tmp_path / "private",
    )
    isolated = other_session.run(
        code=(
            "from tableflow_investigation import scratch; "
            "print((scratch / 'saved.txt').exists())"
        ),
        timeout_seconds=20,
    )
    assert first["ok"] is True
    assert second["ok"] is True
    assert "persisted" in second["receipt"]["stdout"]
    assert first["receipt"]["scratch_session_id"] == second["receipt"]["scratch_session_id"]
    assert isolated["ok"] is True
    assert "False" in isolated["receipt"]["stdout"]
    assert other_session.calls == 1


def test_facts_default_is_local_and_dependency_fields_are_explicit(tmp_path):
    workspace = tmp_path / "input"
    _make_workbook(workspace)
    code = """
from tableflow_investigation import facts
basic = facts.range(file='input.xlsx', sheet='Model', a1='C2:C3')
print('default_deps', 'direct_precedents' in basic['cells'][0])
graph = facts.range(file='input.xlsx', sheet='Model', a1='C2:C3', fields=['formula', 'dependencies'])
print('requested', graph['requested_fields'])
print('explicit_deps', 'direct_precedents' in graph['cells'][0])
"""
    result = InvestigationSession(workspace, private_root=tmp_path / "private").run(
        code=code, timeout_seconds=20
    )
    assert result["ok"] is True
    stdout = result["receipt"]["stdout"]
    assert "default_deps False" in stdout
    assert "explicit_deps True" in stdout
    assert "dependencies" in stdout


def test_facts_requires_exact_bound_filename(tmp_path):
    workspace = tmp_path / "input"
    _make_workbook(workspace)
    result = InvestigationSession(workspace, private_root=tmp_path / "private").run(
        code="from tableflow_investigation import facts; facts.range(sheet='Model', a1='A1')",
        timeout_seconds=20,
    )
    assert result["ok"] is False
    assert result["receipt"]["failure"]["origin"] == "model_program"
    assert "file is required" in result["receipt"]["stderr"]
    assert "input.xlsx" in result["receipt"]["stderr"]


def test_facts_reference_fields_return_version_bound_reference_facts(tmp_path):
    workspace = tmp_path / "input"
    _make_workbook(workspace)
    result = InvestigationSession(workspace, private_root=tmp_path / "private").run(
        code=(
            "from tableflow_investigation import facts; "
            "x=facts.range(file='input.xlsx', sheet='Model', a1='C2:C3', fields=['reference_facts']); "
            "print(len(x['reference_facts']), x['reference_facts'][0]['cell'], x['version_status'])"
        ),
        timeout_seconds=20,
    )
    assert result["ok"] is True
    assert "B2 stable" in result["receipt"]["stdout"]


def test_facts_rejects_non_workbook_inputs_without_guessing_a_reader(tmp_path):
    workspace = tmp_path / "input"
    workspace.mkdir(parents=True)
    (workspace / "rows.csv").write_text("value\n1\n", encoding="utf-8")
    result = InvestigationSession(workspace, private_root=tmp_path / "private").run(
        code=(
            "from tableflow_investigation import facts; "
            "facts.range(file='rows.csv', sheet='Model', a1='A1')"
        ),
        timeout_seconds=20,
    )
    assert result["ok"] is False
    assert result["receipt"]["failure"]["origin"] == "model_program"
    assert "requires a supported workbook" in result["receipt"]["stderr"]


def test_candidate_selector_accepts_unicode_and_spaces_but_not_paths(tmp_path):
    workspace = tmp_path / "input"
    _make_workbook(workspace)
    candidate = tmp_path / "candidate" / "财务 模型.xlsx"
    candidate.parent.mkdir(parents=True, exist_ok=True)
    candidate.write_bytes((workspace / "input.xlsx").read_bytes())

    def resolve(candidate_id, artifact_name):
        assert candidate_id == "c1"
        assert artifact_name == "财务 模型.xlsx"
        return candidate, ""

    session = InvestigationSession(
        workspace,
        private_root=tmp_path / "private",
        candidate_resolver=resolve,
    )
    accepted = session.run(
        code="from tableflow_investigation import inputs; print(sorted(inputs))",
        candidate_id="c1",
        artifact_name="财务 模型.xlsx",
        timeout_seconds=20,
    )
    rejected = session.run(
        code="print('must not run')",
        candidate_id="c1",
        artifact_name="..\\secret.xlsx",
        timeout_seconds=20,
    )
    assert accepted["ok"] is True
    assert "财务 模型.xlsx" in accepted["receipt"]["stdout"]
    assert rejected["receipt"]["error"]["code"] == "invalid_request"
    assert session.calls == 1


@pytest.mark.parametrize(
    ("code", "origin", "actionable"),
    [
        ("raise ValueError('bad investigation')", "model_program", True),
        ("import sys; sys.exit(1)", "unknown", None),
    ],
)
def test_python_failure_preserves_evidence_and_does_not_create_candidate(
    tmp_path, code, origin, actionable
):
    workspace = tmp_path / "input"
    _make_workbook(workspace)
    result = InvestigationSession(workspace, private_root=tmp_path / "private").run(
        code=code,
        timeout_seconds=20,
    )
    assert result["ok"] is False
    receipt = result["receipt"]
    assert receipt["status"] == "failed"
    assert receipt["failure"]["origin"] == origin
    assert receipt["failure"]["model_actionable"] is actionable
    assert receipt["candidate_created"] is False
    assert receipt["candidate_slot_consumed"] is False
    if origin == "model_program":
        assert "Traceback" in receipt["stderr"]


def test_input_write_is_denied_and_traceback_is_actionable(tmp_path):
    workspace = tmp_path / "input"
    _make_workbook(workspace)
    result = InvestigationSession(
        workspace,
        private_root=tmp_path / "private",
        sandbox_enabled=False,
    ).run(
        code="from tableflow_investigation import inputs; inputs['input.xlsx'].write_text('bad')",
        timeout_seconds=20,
    )
    assert result["receipt"]["failure"]["origin"] == "model_program"
    assert result["receipt"]["failure"]["model_actionable"] is True
    assert "sandbox denied write" in result["receipt"]["stderr"]
    assert (workspace / "input.xlsx").stat().st_size > 0


def test_timeout_is_bounded_and_has_no_candidate_side_effect(tmp_path):
    workspace = tmp_path / "input"
    _make_workbook(workspace)
    result = InvestigationSession(workspace, private_root=tmp_path / "private").run(
        code="while True: pass",
        timeout_seconds=1,
    )
    assert result["ok"] is False
    receipt = result["receipt"]
    assert receipt["status"] == "timed_out"
    assert receipt["candidate_created"] is False
    assert receipt["candidate_slot_consumed"] is False


def test_large_investigation_output_is_read_as_bounded_tail(tmp_path):
    workspace = tmp_path / "input"
    _make_workbook(workspace)
    result = InvestigationSession(workspace, private_root=tmp_path / "private").run(
        code="print('x' * 1_100_000)",
        timeout_seconds=20,
    )
    assert result["ok"] is True
    receipt = result["receipt"]
    assert receipt["stdout_truncated"] is True
    assert receipt["stdout_bytes"] > 1_000_000
    assert len(receipt["stdout"].encode("utf-8")) <= 20_000
    assert receipt["output_continuation"]["available"] is False


def test_medium_output_is_bounded_before_it_reaches_model(tmp_path):
    workspace = tmp_path / "input"
    _make_workbook(workspace)
    result = InvestigationSession(workspace, private_root=tmp_path / "private").run(
        code="print('x' * 200_000)",
        timeout_seconds=20,
    )
    assert result["ok"] is True
    receipt = result["receipt"]
    assert receipt["stdout_truncated"] is True
    assert receipt["stdout_bytes"] >= 200_000
    assert len(receipt["stdout"].encode("utf-8")) <= 20_000
    assert "output truncated" in receipt["stdout"]


def test_large_output_uses_existing_observation_transport_for_continuation(tmp_path):
    workspace = tmp_path / "input"
    _make_workbook(workspace)
    transport = ObservationTransport(tmp_path / "observations")
    result = InvestigationSession(
        workspace,
        private_root=tmp_path / "private",
        observation_transport=transport,
    ).run(
        code="print('x' * 1_100_000)",
        timeout_seconds=20,
    )
    assert result["ok"] is True
    continuation = result["receipt"]["output_continuation"]
    assert continuation["observation_id"].startswith("obs_")
    page = transport.read(continuation["observation_id"])
    assert page["delivery_complete"] is False


def test_invalid_request_does_not_consume_call_and_deadline_blocks_before_call(tmp_path):
    workspace = tmp_path / "input"
    _make_workbook(workspace)
    session = InvestigationSession(workspace, private_root=tmp_path / "private", max_calls=1)
    invalid = session.run(code="", timeout_seconds=20)
    assert invalid["receipt"]["error"]["code"] == "invalid_request"
    assert session.calls == 0
    valid = session.run(code="print('ok')", timeout_seconds=20)
    assert valid["ok"] is True
    assert session.calls == 1

    expired = InvestigationSession(
        workspace,
        private_root=tmp_path / "expired",
        deadline_provider=lambda: time.monotonic() - 1,
    )
    blocked = expired.run(code="print('must not run')", timeout_seconds=20)
    assert blocked["receipt"]["error"]["code"] == "task_deadline_exhausted"
    assert expired.calls == 0


@pytest.mark.parametrize("acquired", [True, False])
def test_waiting_for_session_cannot_renew_deadline(tmp_path, monkeypatch, acquired):
    workspace = tmp_path / "input"
    _make_workbook(workspace)
    now = [0.0]
    monkeypatch.setattr(investigation_runtime.time, "monotonic", lambda: now[0])
    session = InvestigationSession(workspace, private_root=tmp_path / "private",
                                   deadline_provider=lambda: 3.0)
    released = []

    class WaitingLock:
        def acquire(self, *, timeout):
            assert timeout == 3
            now[0] = 4.0
            return acquired

        def release(self):
            released.append(True)

    session._lock = WaitingLock()
    monkeypatch.setattr(session, "_run_python", lambda *args: pytest.fail("expired program executed"))
    result = session.run(code="print(1)", timeout_seconds=10)
    assert result["receipt"]["error"]["code"] == "task_deadline_exhausted"
    assert session.calls == 0
    assert bool(released) is acquired


def test_bash_is_not_exposed_without_explicit_isolated_backend(tmp_path, monkeypatch):
    monkeypatch.delenv("DF_PROCESSING_SDK_BASH_BACKEND", raising=False)
    monkeypatch.delenv("DF_PROCESSING_SDK_BASH_TRUSTED_LOCAL", raising=False)
    monkeypatch.delenv("DF_PROCESSING_SDK_BASH_IMAGE", raising=False)
    assert BashBackend.from_environment() is None

    workspace = tmp_path / "input"
    _make_workbook(workspace)
    session = InvestigationSession(workspace, private_root=tmp_path / "private")
    result = session.run(
        command="printf ok",
        timeout_seconds=20,
    )
    assert result["receipt"]["error"]["code"] == "capability_unavailable"
    assert result["receipt"]["candidate_created"] is False
    assert result["receipt"]["error"]["details"]["backend"] == "none"
    assert session.calls == 0


def test_configured_bash_backend_uses_bounded_noninteractive_argv(tmp_path, monkeypatch):
    workspace = tmp_path / "input"
    _make_workbook(workspace)
    backend = BashBackend("trusted-local", "bash", "explicit test backend")
    monkeypatch.setattr(
        investigation_runtime.BashBackend,
        "from_environment",
        classmethod(lambda cls: backend),
    )
    seen = {}

    def fake_run(command, **kwargs):
        seen["command"] = list(command)
        seen["env"] = dict(kwargs["env"])
        return SimpleNamespace(
            returncode=0,
            stdout="",
            stderr="",
            execution_event={"state": "completed", "elapsed_seconds": 0.01},
        )

    monkeypatch.setattr(investigation_runtime, "_run_command", fake_run)
    result = InvestigationSession(workspace, private_root=tmp_path / "private").run(
        command="printf ok", timeout_seconds=20
    )
    assert result["ok"] is True
    assert seen["command"][:3] == ["bash", "--noprofile", "--norc"]
    assert seen["command"][-1].endswith("b.sh")
    assert "DF_API_KEY" not in seen["env"]
    assert "OPENAI_API_KEY" not in seen["env"]
    assert result["receipt"]["backend"] == "trusted-local"
    assert result["receipt"]["candidate_created"] is False


def test_container_backend_receives_only_explicit_environment_and_is_cleaned(
    tmp_path, monkeypatch
):
    workspace = tmp_path / "input"
    _make_workbook(workspace)
    backend = BashBackend("docker", "docker", image="tableflow-test:local")
    seen: dict[str, object] = {}

    def fake_run(command, **kwargs):
        seen["command"] = list(command)
        seen["env"] = dict(kwargs["env"])
        return SimpleNamespace(
            returncode=0,
            stdout="container-ok",
            stderr="",
            execution_event={"state": "completed", "elapsed_seconds": 0.01},
        )

    monkeypatch.setattr(investigation_runtime, "_run_command", fake_run)
    monkeypatch.setattr(
        investigation_runtime.InvestigationSession,
        "_container_cleanup",
        staticmethod(
            lambda _backend, _name, _cidfile: {
                "owner": "bash_container",
                "complete": True,
                "safe_to_reuse": True,
                "status": "removed",
            }
        ),
    )
    session = InvestigationSession(workspace, private_root=tmp_path / "private")
    result = session._run_bash(
        "printf ok",
        {"input.xlsx": workspace / "input.xlsx"},
        20,
        "",
        "",
        backend,
    )
    command = seen["command"]
    assert isinstance(command, list)
    assert "--pull=never" in command
    assert "--name" in command
    assert "--cidfile" in command
    assert "--memory" in command and "--cpus" in command and "--pids-limit" in command
    assert any(str(item).startswith("TABLEFLOW_INVESTIGATION_INPUTS=") for item in command)
    assert any(str(item) == "PYTHONPATH=/runtime:/sdk-sandbox" for item in command)
    assert any("/sdk-sandbox:ro" in str(item) for item in command)
    assert result["receipt"]["container_cleanup"]["complete"] is True
    assert result["receipt"]["facts_service_stopped"] is True


def test_container_backend_requires_a_local_image_without_pulling(tmp_path, monkeypatch):
    monkeypatch.setenv("DF_PROCESSING_SDK_BASH_BACKEND", "docker")
    monkeypatch.setenv("DF_PROCESSING_SDK_BASH_IMAGE", "tableflow-test:local")
    monkeypatch.setattr(investigation_runtime.shutil, "which", lambda name: "docker.exe")
    calls = []

    def fake_probe(argv, **kwargs):
        calls.append((list(argv), dict(kwargs)))
        return SimpleNamespace(returncode=1)

    monkeypatch.setattr(investigation_runtime.subprocess, "run", fake_probe)
    assert BashBackend.from_environment() is None
    assert calls[0][0] == ["docker.exe", "image", "inspect", "tableflow-test:local"]
    assert calls[0][1]["stdin"] is investigation_runtime.subprocess.DEVNULL


def test_mcp_registration_matches_backend_capability(tmp_path, monkeypatch):
    monkeypatch.delenv("DF_PROCESSING_SDK_BASH_BACKEND", raising=False)
    monkeypatch.delenv("DF_PROCESSING_SDK_BASH_TRUSTED_LOCAL", raising=False)
    monkeypatch.delenv("DF_PROCESSING_SDK_BASH_IMAGE", raising=False)
    (tmp_path / "input.csv").write_text("value\n1\n", encoding="utf-8")
    server = build_processing_mcp_server(tmp_path)
    list_handler = server["instance"]._request_handlers["tools/list"].handler
    listed = asyncio.run(list_handler(None, ListToolsRequest()))
    names = {tool.name for tool in listed.tools}
    assert "investigate_python" in names
    assert "run_bash" not in names
    investigate_definition = next(tool for tool in listed.tools if tool.name == "investigate_python")
    assert "from tableflow_task import inputs, scratch, outputs, facts" in investigate_definition.description
    assert "outputs is a read-only" in investigate_definition.description

    call_handler = server["instance"]._request_handlers["tools/call"].handler
    response = asyncio.run(
        call_handler(
            None,
            CallToolRequestParams(name="investigate_python", arguments={"code": "print('mcp-ok')"}),
        )
    )
    assert response.is_error is False
    payload = json.loads(response.content[0].text)
    assert payload["status"] == "completed"
    assert "mcp-ok" in payload["stdout"]
