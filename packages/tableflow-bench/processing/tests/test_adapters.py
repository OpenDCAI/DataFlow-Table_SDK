from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
import pytest
from argparse import Namespace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit
from unittest.mock import patch

from openpyxl import Workbook, load_workbook

from tableflow_bench.processing.adapters import (
    ClaudeCodeAdapter,
    CodexAdapter,
    OurAdapter,
    build_claude_command,
    build_claude_env,
    build_codex_command,
    parse_claude_usage,
    parse_claude_response_models,
    parse_codex_usage,
    provider_fatal_reason,
    resolve_cli,
    _apply_model_call_limit,
    _api_profile,
    _attach_transport_usage,
    _attach_timing,
    _profiled_extra_body,
    _profiled_our_runtime_env,
    _run_process,
    _runtime_recovery_facts,
    _write_codex_catalog,
    _require_cli_prompt,
)
from tableflow_bench.processing.contracts import (
    AdapterOutcome,
    AdapterRequest,
    BenchmarkCase,
    OracleSpec,
    PublicWorkspace,
    UsageMetrics,
)
from tableflow_bench.processing.our_worker import (
    _configure_task_timeouts,
    _failure_payload,
    _private_runtime_root,
)


def test_worker_total_timeout_is_not_single_script_timeout():
    with patch.dict(os.environ, {
        "TABLEFLOW_BENCH_TASK_TIMEOUT_SEC": "1800",
        "DF_PROCESSING_SDK_EXEC_TIMEOUT_SEC": "180",
    }, clear=True):
        _configure_task_timeouts()
        # A floored monotonic deadline can be 1s below the nominal budget due
        # to floating-point cancellation; the frozen R1 parent reproduces it.
        assert os.environ["DF_PROCESSING_SDK_TASK_TOTAL_TIMEOUT_SEC"] in {"1769", "1770"}
        assert os.environ["DF_PROCESSING_SDK_PROVIDER_TASK_TIMEOUT_SEC"] in {"1769", "1770"}
        assert os.environ["DF_PROCESSING_SDK_EXEC_TIMEOUT_SEC"] == "180"


def test_worker_explicit_limits_cannot_exceed_outer_deadline():
    with patch.dict(os.environ, {
        "TABLEFLOW_BENCH_TASK_TIMEOUT_SEC": "1800",
        "DF_PROCESSING_SDK_TASK_TOTAL_TIMEOUT_SEC": "900",
        "DF_PROCESSING_SDK_PROVIDER_TASK_TIMEOUT_SEC": "3600",
    }, clear=True):
        _configure_task_timeouts()
        assert os.environ["DF_PROCESSING_SDK_TASK_TOTAL_TIMEOUT_SEC"] == "900"
        assert os.environ["DF_PROCESSING_SDK_PROVIDER_TASK_TIMEOUT_SEC"] in {"1769", "1770"}


def request(root: Path) -> AdapterRequest:
    workspace = PublicWorkspace(
        root=root,
        input_path=root / "input" / "input.xlsx",
        output_path=root / "output" / "output.xlsx",
    )
    case = BenchmarkCase(
        category="Template",
        source_id="secret-id",
        instruction="Complete the model.",
        input_path=workspace.input_path,
        category_root=root,
        oracle=OracleSpec(root / "gold.xlsx", "Sheet!A1", ()),
    )
    return AdapterRequest(
        case=case,
        workspace=workspace,
        tool_bin=root / "tool_bin",
        prompt="same prompt",
        log_dir=root / "logs",
        model="claude-sonnet-5",
        base_url="https://gateway.example",
        api_key="top-secret",
        timeout_sec=60,
        context_window=200000,
    )


def test_chat_no_reasoning_profile_is_explicit_and_task_local(tmp_path: Path) -> None:
    req = request(tmp_path)
    req = AdapterRequest(
        **{
            **req.__dict__,
            "runtime_env": {
                **req.runtime_env,
                "TABLEFLOW_BENCH_API_PROFILE": "chat_no_explicit_reasoning",
            },
        }
    )

    assert _api_profile(req) == "chat_no_explicit_reasoning"
    runtime = _profiled_our_runtime_env(req.runtime_env, _api_profile(req))
    assert runtime["DF_PROCESSING_SWE_PROVIDER_PROTOCOL"] == "openai_chat"
    assert "DF_PROCESSING_SDK_PROVIDER_PROTOCOL" not in runtime
    assert runtime["DF_PROCESSING_SDK_CHAT_REASONING_EFFORT"] == ""
    assert "DF_PROCESSING_SDK_THINKING" not in runtime


def test_chat_no_reasoning_profile_preserves_unrelated_provider_options() -> None:
    original = {
        "thinking": {"type": "enabled"},
        "reasoning": {"effort": "medium"},
        "reasoning_effort": "medium",
        "include": ["reasoning.encrypted_content", "message.output_text"],
        "chat_template_kwargs": {
            "thinking": True,
            "reasoning_effort": True,
            "custom": "keep",
        },
        "custom_top_level": 7,
    }

    profiled = _profiled_extra_body(original, "chat_no_explicit_reasoning")

    assert profiled == {
        "include": ["message.output_text"],
        "chat_template_kwargs": {"custom": "keep"},
        "custom_top_level": 7,
    }
    assert original["reasoning_effort"] == "medium"


def test_cost_admission_stop_does_not_kill_local_tools(monkeypatch, tmp_path):
    import tableflow_bench.processing.adapters as adapters
    req = request(tmp_path)
    req.workspace.input_path.parent.mkdir(parents=True)
    req.workspace.output_path.parent.mkdir(parents=True)
    req.workspace.input_path.write_bytes(b'offline fixture')
    req.runtime_env['TABLEFLOW_BENCH_TOKEN_COST_BUDGET'] = json.dumps({
        'limit': 1.3, 'unit': 'CC-Kiro platform units', 'input_rate': .8,
        'output_rate': 4, 'cache_read_rate': .08, 'cache_write_rate': 1})
    instances = []
    original = adapters.ProviderCallProxy
    def capture(*a, **kw):
        proxy = original(*a, **kw)
        instances.append(proxy)
        return proxy
    def process(**kw):
        proxy = instances[0]
        proxy._state.cost_stop_reason = 'token_cost_limit_reached'
        assert proxy.in_flight_count == 0
        assert kw['abort_check']() is None
        return AdapterOutcome(status='agent_failure', duration_sec=0)
    monkeypatch.setattr(adapters, 'ProviderCallProxy', capture)
    monkeypatch.setattr(adapters, '_run_process', process)
    result = adapters.OurAdapter().run(req)
    assert result.metadata['operational_status'] == 'resource_limit'
    assert result.metadata['last_execution_code'] == 'token_cost_limit_reached'
    assert not result.retryable


class _LocalChatHandler(BaseHTTPRequestHandler):
    calls = 0
    bodies: list[dict[str, object]] = []
    paths: list[str] = []

    def do_POST(self) -> None:  # noqa: N802
        type(self).calls += 1
        raw = self.rfile.read(int(self.headers.get("Content-Length", "0") or 0))
        body = json.loads(raw.decode("utf-8"))
        type(self).bodies.append(body)
        type(self).paths.append(urlsplit(self.path).path)
        payload = json.dumps(
            {
                "model": body.get("model", "claude-sonnet-5"),
                "choices": [
                    {"message": {"role": "assistant", "content": "READY"}}
                ],
                "usage": {
                    "prompt_tokens": 7,
                    "completion_tokens": 1,
                    "total_tokens": 8,
                },
            }
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: object) -> None:
        return


class AdapterTests(unittest.TestCase):
    def test_worker_preserves_structured_runtime_pause(self) -> None:
        pause = RuntimeError("pause_diagnosis")
        pause.control_event = {  # type: ignore[attr-defined]
            "schema_version": "tableflow.processing.execution-event.v2",
            "decision": "pause_diagnosis",
            "origin": "unknown",
        }

        payload = _failure_payload(pause)

        self.assertEqual(payload["operational_status"], "awaiting_diagnosis")
        self.assertEqual(payload["runtime_control_event"]["origin"], "unknown")

    def test_runtime_pause_uses_structured_event_without_error_text_inference(self) -> None:
        facts = _runtime_recovery_facts(
            {
                "runtime_control_event": {
                    "schema_version": "tableflow.processing.execution-event.v2",
                    "stage": "python",
                    "code": "python_timeout",
                    "state": "interrupted",
                    "origin": "unknown",
                    "model_actionable": None,
                    "decision": "pause_diagnosis",
                    "effects": {
                        "request": "unknown",
                        "session": "unknown",
                        "script": "unknown",
                    },
                },
                "error": "misleading text: retry this model error",
            }
        )

        self.assertEqual(facts["operational_status"], "awaiting_diagnosis")
        self.assertEqual(facts["failure_origin"], "unknown")
        self.assertEqual(facts["dispatch_decision"], "pause_diagnosis")

    def test_runtime_pause_projects_nested_execution_event_facts(self) -> None:
        facts = _runtime_recovery_facts(
            {
                "runtime_control_event": {
                    "decision": "pause_diagnosis",
                    "execution_event": {
                        "schema_version": "tableflow.processing.execution-event.v2",
                        "stage": "calculation",
                        "code": "python_total_timeout",
                        "state": "interrupted",
                        "origin": "unknown",
                    },
                }
            }
        )

        self.assertEqual(facts["last_execution_stage"], "calculation")
        self.assertEqual(facts["last_execution_code"], "python_total_timeout")
        self.assertEqual(facts["failure_origin"], "unknown")

    def test_common_adapter_timing_subtracts_only_provider_wait(self) -> None:
        outcome = AdapterOutcome(status="completed", duration_sec=12.5)

        _attach_timing(
            outcome,
            {
                "provider_wait_seconds": 8.25,
                "provider_wait_wall_seconds": 8.25,
                "provider_request_interval_count": 1,
                "provider_request_interval_clipped_count": 0,
                "provider_window_known": True,
                "provider_in_flight_count": 0,
                "provider_timing_missing_interval_count": 0,
                "provider_timing_complete": True,
                "provider_boundary_note": "test_boundary",
            },
            adapter_window=(0.0, 12.5),
        )

        self.assertEqual(
            outcome.metadata["timing"],
            {
                "schema_version": "tableflow.adapter-timing.v2",
                "adapter_wall_seconds": 12.5,
                "adapter_window_seconds": 12.5,
                "provider_wait_seconds": 8.25,
                "provider_wait_wall_seconds": 8.25,
                "adapter_non_request_seconds": 4.25,
                "agent_local_seconds": 4.25,
                "provider_request_interval_count": 1,
                "provider_request_interval_clipped_count": 0,
                "provider_window_known": True,
                "provider_in_flight_count": 0,
                "provider_timing_missing_interval_count": 0,
                "provider_timing_complete": True,
                "provider_timing_unknown_reason": None,
                "provider_full_intervals_inside_window": True,
                "provider_boundary_note": "test_boundary",
                "excel_queue_seconds": None,
                "excel_reservation_held_seconds": None,
                "excel_call_seconds_by_stage": None,
                "candidate_check_seconds_by_stage": None,
                "candidate_check_timing_note": "inclusive wall time; nested stages must not be added together or subtracted again from local time",
                "excel_call_timing_note": "instrumented COM call wall time including explicit COM busy retries; not CPU time; missing stages are not zero",
                "runtime_timing_file_count": 0,
                "runtime_timing_parse_error_count": 0,
                "provider_wait_measurement": (
                    "window_clipped_request_interval_union_for_wall_time; "
                    "cumulative_wall_time_for_billing"
                ),
                "adapter_non_request_measurement": (
                    "declared_execution_window_minus_window_clipped_provider_request_interval_union; "
                    "null_when_timing_incomplete"
                ),
                "includes_workspace_staging": False,
                "includes_batch_queue": False,
                "includes_official_scoring": False,
            },
        )

    def test_common_adapter_timing_does_not_publish_incomplete_residual(self) -> None:
        outcome = AdapterOutcome(status="infra_failure", duration_sec=12.5)

        _attach_timing(
            outcome,
            {
                "provider_wait_seconds": 8.25,
                "provider_wait_wall_seconds": 8.25,
                "provider_request_interval_count": 0,
                "provider_in_flight_count": 1,
                "provider_timing_missing_interval_count": 0,
                "provider_timing_complete": False,
            },
        )

        timing = outcome.metadata["timing"]
        self.assertIsNone(timing["adapter_non_request_seconds"])
        self.assertIsNone(timing["agent_local_seconds"])

    def test_common_adapter_timing_does_not_turn_clipped_wait_into_zero(self) -> None:
        outcome = AdapterOutcome(status="infra_failure", duration_sec=12.0)

        _attach_timing(
            outcome,
            {
                "provider_wait_seconds": 20.0,
                "provider_wait_wall_seconds": 12.0,
                "provider_request_interval_count": 1,
                "provider_request_interval_clipped_count": 1,
                "provider_window_known": True,
                "provider_in_flight_count": 0,
                "provider_timing_missing_interval_count": 0,
                "provider_timing_complete": False,
                "provider_timing_unknown_reason": (
                    "request_interval_crossed_adapter_window"
                ),
            },
            adapter_window=(0.0, 12.0),
        )

        timing = outcome.metadata["timing"]
        self.assertEqual(timing["provider_wait_wall_seconds"], 12.0)
        self.assertEqual(timing["provider_request_interval_clipped_count"], 1)
        self.assertIsNone(timing["adapter_non_request_seconds"])
        self.assertIsNone(timing["agent_local_seconds"])

    def test_common_adapter_timing_treats_missing_snapshot_as_unknown(self) -> None:
        outcome = AdapterOutcome(status="completed", duration_sec=12.5)

        _attach_timing(outcome, {})

        timing = outcome.metadata["timing"]
        self.assertFalse(timing["provider_timing_complete"])
        self.assertIsNone(timing["adapter_non_request_seconds"])
        self.assertIsNone(timing["agent_local_seconds"])
        self.assertEqual(
            timing["provider_timing_unknown_reason"],
            "timing_snapshot_missing_or_incomplete",
        )

    def test_transport_proxy_usage_is_authoritative_for_cost_accounting(self) -> None:
        agent_usage = UsageMetrics(
            input_tokens=10,
            output_tokens=20,
            cache_read_tokens=30,
            cache_write_tokens=40,
        )
        transport_usage = UsageMetrics(
            input_tokens=100,
            output_tokens=200,
            cache_read_tokens=300,
            cache_write_tokens=400,
        )
        outcome = AdapterOutcome(status="completed", duration_sec=0.0, usage=agent_usage)

        _attach_transport_usage(outcome, transport_usage)

        self.assertEqual(outcome.usage, transport_usage)
        self.assertEqual(outcome.metadata["usage_source"], "transport_proxy")
        self.assertFalse(outcome.metadata["transport_usage_matches_recorded"])
        self.assertEqual(
            outcome.metadata["agent_final_usage"],
            {
                "input_tokens": 10,
                "output_tokens": 20,
                "cache_read_tokens": 30,
                "cache_write_tokens": 40,
                "reported_cost_usd": None,
                "reported_credit_usage": None,
                "reported_credit_unit": None,
            },
        )


    def test_our_worker_keeps_private_runtime_out_of_descriptive_result_path(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            project = Path(temporary)
            attempt = (
                project
                / "runs"
                / "spreadsheetbench2"
                / "claude-sonnet-5"
                / "processing-comparison"
                / "run1"
                / "tasks"
                / "Financial_Model__02_04"
                / "our"
                / "work"
                / "task-opaque"
                / "attempt_01"
            )
            args = Namespace(
                result_json=attempt / "logs" / "sdk_result.json",
                task_key="task-opaque",
                model="claude-sonnet-5",
                artifact_kind="workbook",
            )

            first = _private_runtime_root(args, "Complete the workbook.")
            second = _private_runtime_root(args, "Complete the workbook.")

            self.assertEqual(first, second)
            self.assertEqual(first.parent.parent.name, ".processing-private")
            self.assertLess(len(str(first)), len(str(attempt / "r")))
            pointer = json.loads(
                (attempt / "logs" / "private_runtime.json").read_text(encoding="utf-8")
            )
            self.assertEqual(pointer["private_runtime_root"], str(first))
            self.assertIn("descriptive public results", pointer["path_policy"])

    def test_our_adapter_recovers_only_a_committed_prior_checkpoint(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            task_root = Path(temporary) / "task"
            prior = task_root / "attempt_01"
            current = task_root / "attempt_02"
            req = request(current)
            req.workspace.input_path.parent.mkdir(parents=True)
            req.workspace.input_path.write_bytes(b"placeholder")
            private_runtime = (
                Path(temporary)
                / "runs"
                / ".processing-private"
                / "0123456789abcdef"
                / "r"
            )
            candidate = private_runtime / ".p" / "active" / "p1" / "o" / "input.xlsx"
            candidate.parent.mkdir(parents=True)
            workbook = Workbook()
            workbook.active["A1"] = "recovered"
            workbook.save(candidate)
            prior.mkdir(parents=True, exist_ok=True)
            (prior / "record.json").write_text(
                json.dumps(
                    {
                        "status": "infra_failure",
                        "retryable": True,
                    }
                ),
                encoding="utf-8",
            )
            pointer = prior / "logs" / "private_runtime.json"
            pointer.parent.mkdir(parents=True)
            pointer.write_text(
                json.dumps({"private_runtime_root": str(private_runtime)}),
                encoding="utf-8",
            )
            manifest = private_runtime / ".p" / "active" / "workspace" / "workspace_manifest.json"
            manifest.parent.mkdir(parents=True)
            manifest.write_text(
                json.dumps(
                    {
                        "committed_id": "step_001",
                        "versions": [
                            {
                                "candidate_id": "step_001",
                                "probe_dir": "p1",
                                "committed": True,
                                "artifact_usable": True,
                                "execution_verified": True,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            with patch("tableflow_bench.processing.adapters._run_process") as run:
                outcome = OurAdapter().run(req)

            self.assertEqual(run.call_count, 0)
            self.assertEqual(outcome.status, "completed")
            self.assertEqual(outcome.output_path, str(req.workspace.output_path))
            self.assertEqual(outcome.metadata["model_call_count"], 0)
            self.assertEqual(
                outcome.metadata["committed_checkpoint_recovery"][
                    "committed_checkpoint_id"
                ],
                "step_001",
            )
            recovered = load_workbook(req.workspace.output_path, data_only=False)
            try:
                self.assertEqual(recovered.active["A1"].value, "recovered")
            finally:
                recovered.close()

    def test_our_adapter_recovers_verified_candidate_after_host_interruption(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            task_root = Path(temporary) / "task"
            prior = task_root / "attempt_01"
            current = task_root / "attempt_02"
            req = request(current)
            req.workspace.input_path.parent.mkdir(parents=True)
            req.workspace.input_path.write_bytes(b"placeholder")
            private_runtime = (
                Path(temporary)
                / "runs"
                / ".processing-private"
                / "0123456789abcdef"
                / "r"
            )
            candidate_root = private_runtime / ".p" / "active" / "p2"
            candidate = candidate_root / "o" / "input.xlsx"
            candidate.parent.mkdir(parents=True)
            workbook = Workbook()
            workbook.active["A1"] = "verified-before-interruption"
            workbook.save(candidate)
            (candidate_root / "candidate.json").write_text(
                json.dumps(
                    {
                        "accepted": True,
                        "candidate_id": "candidate_2",
                        "probe_index": 2,
                        "artifact_usable": True,
                        "execution_verified": True,
                        "factual_blockers": [],
                        "execution": {"ok": True, "returncode": 0},
                    }
                ),
                encoding="utf-8",
            )
            manifest_path = private_runtime / ".p" / "active" / "workspace" / "workspace_manifest.json"
            manifest_path.parent.mkdir(parents=True, exist_ok=True)
            manifest_path.write_text(
                json.dumps(
                    {
                        "committed_id": "candidate_2",
                        "versions": [
                            {
                                "candidate_id": "candidate_2",
                                "probe_dir": "p2",
                                "committed": True,
                                "artifact_usable": True,
                                "execution_verified": True,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            prior.mkdir(parents=True, exist_ok=True)
            (prior / "record.json").write_text(
                json.dumps({"status": "infra_failure", "retryable": True}),
                encoding="utf-8",
            )
            pointer = prior / "logs" / "private_runtime.json"
            pointer.parent.mkdir(parents=True)
            pointer.write_text(
                json.dumps({"private_runtime_root": str(private_runtime)}),
                encoding="utf-8",
            )

            with patch("tableflow_bench.processing.adapters._run_process") as run:
                outcome = OurAdapter().run(req)

            self.assertEqual(run.call_count, 0)
            self.assertEqual(outcome.status, "completed")
            evidence = outcome.metadata["committed_checkpoint_recovery"]
            self.assertEqual(evidence["committed_checkpoint_id"], "candidate_2")
            recovered = load_workbook(req.workspace.output_path, data_only=False)
            try:
                self.assertEqual(
                    recovered.active["A1"].value,
                    "verified-before-interruption",
                )
            finally:
                recovered.close()

    def test_visualization_route_requires_a_real_chart_object(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            req = request(root)
            req.workspace.input_path.parent.mkdir(parents=True)
            req.workspace.output_path.parent.mkdir(parents=True)
            req.workspace.input_path.write_bytes(b"placeholder")
            visualization_case = BenchmarkCase(
                category="Visualization",
                source_id=req.case.source_id,
                instruction="Create a chart.",
                input_path=req.case.input_path,
                category_root=req.case.category_root,
                oracle=req.case.oracle,
            )
            visualization_request = AdapterRequest(
                **{**req.__dict__, "case": visualization_case}
            )
            commands: list[list[str]] = []

            def fake_process(**kwargs):  # type: ignore[no-untyped-def]
                commands.append(kwargs["command"])
                return AdapterOutcome(status="agent_failure", duration_sec=0)

            with patch(
                "tableflow_bench.processing.adapters._run_process",
                side_effect=fake_process,
            ):
                OurAdapter().run(visualization_request)

        flag = commands[0].index("--required-chart-count")
        self.assertEqual(commands[0][flag + 1], "1")

    def test_claude_extra_body_is_json_and_not_part_of_the_prompt(self) -> None:
        env = build_claude_env(
            api_key="secret",
            base_url="https://gateway.example",
            model="deepseek-v4-flash",
            extra_body={"chat_template_kwargs": {"thinking": True}},
        )
        self.assertEqual(
            json.loads(env["CLAUDE_CODE_EXTRA_BODY"]),
            {"chat_template_kwargs": {"thinking": True}},
        )

    def test_call_limit_keeps_an_existing_artifact_but_stops_the_agent(self) -> None:
        completed = AdapterOutcome(
            status="completed",
            duration_sec=1,
            output_path="output.xlsx",
        )
        _apply_model_call_limit(completed, count=50, limit=50, reached=True)
        self.assertEqual(completed.status, "completed")
        self.assertIn("call limit reached", completed.error or "")
        self.assertTrue(completed.metadata["artifact_before_call_limit"])

        failed = AdapterOutcome(status="infra_failure", duration_sec=1, retryable=True)
        _apply_model_call_limit(failed, count=50, limit=50, reached=True)
        self.assertEqual(failed.status, "agent_failure")
        self.assertFalse(failed.retryable)

    def test_process_timeout_is_bounded_and_keeps_file_logs(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            req = request(root)
            req.workspace.input_path.parent.mkdir(parents=True)
            req.workspace.output_path.parent.mkdir(parents=True)
            req.workspace.input_path.write_bytes(b"placeholder")
            req = AdapterRequest(**{**req.__dict__, "timeout_sec": 1})
            started = time.perf_counter()
            outcome = _run_process(
                agent="timeout_test",
                command=[
                    sys.executable,
                    "-c",
                    "import time\nprint('started', flush=True)\ntime.sleep(60)",
                ],
                request=req,
                env=dict(os.environ),
                stdin_text=req.prompt,
                usage_parser=lambda _text: UsageMetrics(),
            )
            self.assertEqual(outcome.status, "infra_failure")
            self.assertTrue(outcome.retryable)
            self.assertLess(time.perf_counter() - started, 10)
            self.assertIn(
                "started",
                (req.log_dir / "stdout.jsonl").read_text(encoding="utf-8"),
            )
            self.assertEqual(
                (req.log_dir / "stdin.txt").read_text(encoding="utf-8"),
                req.prompt,
            )
            self.assertEqual(
                (req.log_dir / "stdin.txt").read_bytes(),
                req.prompt.encode("utf-8"),
            )

    def test_process_is_stopped_by_provider_operational_halt(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            req = request(root)
            req.workspace.input_path.parent.mkdir(parents=True)
            req.workspace.output_path.parent.mkdir(parents=True)
            req.workspace.input_path.write_bytes(b"placeholder")
            started = time.perf_counter()
            outcome = _run_process(
                agent="provider_halt_test",
                command=[sys.executable, "-c", "import time; time.sleep(60)"],
                request=req,
                env=dict(os.environ),
                stdin_text=None,
                usage_parser=lambda _text: UsageMetrics(),
                abort_check=lambda: "upstream_http_500: diagnostic failure",
            )
            self.assertEqual(outcome.status, "infra_failure")
            self.assertTrue(outcome.retryable)
            self.assertIn("diagnostic failure", outcome.error or "")
            self.assertLess(time.perf_counter() - started, 10)

    def test_cli_backends_share_prompt_and_our_uses_instruction(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            req = request(root)
            req.workspace.input_path.parent.mkdir(parents=True)
            req.workspace.output_path.parent.mkdir(parents=True)
            req.workspace.input_path.write_bytes(b"placeholder")
            captured: list[str | None] = []
            our_commands: list[list[str]] = []
            our_envs: list[dict[str, str]] = []
            codex_homes: list[str] = []
            claude_base_urls: list[str] = []

            def fake_process(**kwargs):  # type: ignore[no-untyped-def]
                captured.append(kwargs["stdin_text"])
                if kwargs["agent"] == "our":
                    our_commands.append(kwargs["command"])
                    our_envs.append(kwargs["env"])
                if kwargs["agent"] == "claude_code":
                    claude_base_urls.append(kwargs["env"]["ANTHROPIC_BASE_URL"])
                if kwargs["agent"] == "codex":
                    codex_homes.append(kwargs["env"]["CODEX_HOME"])
                return AdapterOutcome(status="agent_failure", duration_sec=0)

            with patch(
                "tableflow_bench.processing.adapters._run_process",
                side_effect=fake_process,
            ), patch(
                "tableflow_bench.processing.adapters._load_codex_model_catalog",
                return_value=(root / "models.json", {"models": [{
                    "slug": "gpt-5.5",
                    "model_messages": {"instructions_template": "Offline fixture instructions"},
                }]}),
            ):
                OurAdapter().run(req)
                ClaudeCodeAdapter(executable="claude.cmd").run(req)
                CodexAdapter(executable="codex.exe").run(req)

            self.assertFalse((req.log_dir / "prompt.txt").exists())
            self.assertEqual(
                (req.log_dir / "module_objective.txt").read_text(encoding="utf-8"),
                req.case.instruction,
            )
            objective_flag = our_commands[0].index("--objective-file")
            self.assertEqual(
                Path(our_commands[0][objective_flag + 1]),
                req.log_dir / "module_objective.txt",
            )
            self.assertNotIn("--prompt-file", our_commands[0])
            self.assertEqual(len(our_envs), 1)
            for key in ("NO_PROXY", "no_proxy"):
                bypass = set(our_envs[0][key].split(","))
                self.assertTrue({"127.0.0.1", "localhost", "::1"} <= bypass)
            self.assertEqual(
                captured,
                [None, _require_cli_prompt(req), _require_cli_prompt(req)],
            )
            self.assertTrue(captured[1].endswith(req.prompt))
            self.assertEqual(len(claude_base_urls), 1)
            claude_proxy = urlsplit(claude_base_urls[0])
            self.assertEqual(claude_proxy.scheme, "http")
            self.assertEqual(claude_proxy.hostname, "127.0.0.1")
            self.assertIsNotNone(claude_proxy.port)
            expected_home = (req.log_dir / "codex_home").resolve()
            self.assertEqual(codex_homes, [str(expected_home)])
            self.assertTrue(expected_home.is_dir())
            self.assertFalse((expected_home / "AGENTS.md").exists())

    def test_commands_use_exact_model_and_never_embed_api_key(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            req = request(Path(temporary))
            claude = build_claude_command("claude.cmd", req.model)
            codex = build_codex_command(
                "codex.exe",
                request=req,
                catalog_path=req.log_dir / "catalog.json",
            )
            self.assertIn("claude-sonnet-5", claude)
            self.assertIn("claude-sonnet-5", codex)
            self.assertIn("--bare", claude)
            self.assertIn("--safe-mode", claude)
            setting_sources = claude.index("--setting-sources")
            self.assertEqual(claude[setting_sources + 1], "")
            self.assertIn("--strict-mcp-config", claude)
            self.assertNotIn(req.api_key, " ".join(claude))
            self.assertNotIn(req.api_key, " ".join(codex))
            self.assertEqual(codex[-1], "-")
            self.assertNotIn("--approve-for-me", codex)
            self.assertIn("--dangerously-bypass-approvals-and-sandbox", codex)
            self.assertNotIn("--sandbox", codex)
            self.assertIn("project_doc_max_bytes=0", codex)
            self.assertNotIn("--ask-for-approval", codex)
            self.assertNotIn("multi_agent", codex)
            self.assertNotIn("include_environment_context=false", codex)
            self.assertIn('model_providers.tableflow_gateway.wire_api="responses"', codex)

    def test_codex_catalog_reuses_native_instructions_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "models_cache.json"
            template = "You are Codex. Native instructions stay byte-for-byte."
            source.write_text(
                json.dumps(
                    {
                        "client_version": "0.test",
                        "etag": "native-etag",
                        "models": [
                            {
                                "slug": "gpt-5.5",
                                "display_name": "gpt-5.5",
                                "context_window": 272000,
                                "max_context_window": 272000,
                                "shell_type": "shell_command",
                                "model_messages": {
                                    "instructions_template": template,
                                    "approvals": None,
                                },
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            output = root / "catalog.json"
            with patch.dict(
                os.environ,
                {"TABLEFLOW_BENCH_CODEX_MODEL_CATALOG": str(source)},
            ):
                metadata = _write_codex_catalog(
                    output,
                    model="claude-sonnet-5",
                    context_window=200000,
                )

            profile = json.loads(output.read_text(encoding="utf-8"))["models"][0]
            self.assertEqual(profile["slug"], "claude-sonnet-5")
            self.assertEqual(profile["context_window"], 200000)
            self.assertEqual(profile["max_context_window"], 200000)
            self.assertEqual(
                profile["model_messages"]["instructions_template"], template
            )
            self.assertNotIn("base_instructions", profile)
            self.assertEqual(metadata["source_model"], "gpt-5.5")

    @pytest.mark.integration
    def test_real_codex_cli_request_keeps_only_bundled_system_skills(self) -> None:
        try:
            executable = resolve_cli("codex")
        except FileNotFoundError:
            self.skipTest("Codex CLI is not installed")

        _LocalChatHandler.calls = 0
        _LocalChatHandler.bodies = []
        _LocalChatHandler.paths = []
        upstream = ThreadingHTTPServer(("127.0.0.1", 0), _LocalChatHandler)
        thread = threading.Thread(target=upstream.serve_forever, daemon=True)
        thread.start()
        host, port = upstream.server_address[:2]
        try:
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                req = request(root)
                req.workspace.input_path.parent.mkdir(parents=True)
                req.workspace.output_path.parent.mkdir(parents=True)
                req.workspace.input_path.write_bytes(b"placeholder")
                req = AdapterRequest(
                    **{
                        **req.__dict__,
                        "base_url": f"http://{host}:{port}",
                        "api_key": "offline-test-key",
                        "model_call_limit": 1,
                    }
                )

                outcome = CodexAdapter(executable=executable).run(req)
                trace_path = req.log_dir / "codex_bridge_requests.jsonl"
                first_request = json.loads(
                    trace_path.read_text(encoding="utf-8").splitlines()[0]
                )
                serialized = json.dumps(first_request, ensure_ascii=False)

                self.assertEqual(outcome.return_code, 0)
                self.assertEqual(_LocalChatHandler.calls, 1)
                self.assertEqual(first_request["model"], req.model)
                self.assertIn(req.prompt, serialized)
                self.assertTrue(
                    str(first_request.get("instructions") or "").startswith(
                        "You are Codex"
                    )
                )
                self.assertNotIn(
                    "You are a coding agent. Complete the user's task",
                    serialized,
                )
                self.assertIn("<skills_instructions>", serialized)
                self.assertIn("<environment_context>", serialized)
                self.assertNotIn("# AGENTS.md instructions", serialized)
                self.assertNotIn("Vibe Coding", serialized)
                self.assertEqual(
                    outcome.metadata["codex_native_profile"]["source_model"],
                    "gpt-5.5",
                )
                codex_home = req.log_dir / "codex_home"
                self.assertFalse((codex_home / "AGENTS.md").exists())
                skill_files = list(codex_home.glob("skills/**/SKILL.md"))
                self.assertTrue(skill_files)
                self.assertTrue(
                    all(".system" in skill_file.parts for skill_file in skill_files)
                )
                inherited_home = os.getenv("CODEX_HOME")
                if inherited_home:
                    self.assertNotIn(
                        Path(inherited_home).resolve().as_posix(),
                        serialized.replace("\\", "/"),
                    )
        finally:
            upstream.shutdown()
            upstream.server_close()
            thread.join(timeout=5)

    def test_real_claude_cli_uses_chat_bridge_for_non_claude_model(self) -> None:
        try:
            executable = resolve_cli("claude")
        except FileNotFoundError:
            self.skipTest("Claude Code CLI is not installed")

        _LocalChatHandler.calls = 0
        _LocalChatHandler.bodies = []
        _LocalChatHandler.paths = []
        upstream = ThreadingHTTPServer(("127.0.0.1", 0), _LocalChatHandler)
        thread = threading.Thread(target=upstream.serve_forever, daemon=True)
        thread.start()
        host, port = upstream.server_address[:2]
        try:
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                req = request(root)
                req.workspace.input_path.parent.mkdir(parents=True)
                req.workspace.output_path.parent.mkdir(parents=True)
                req.workspace.input_path.write_bytes(b"placeholder")
                req = AdapterRequest(
                    **{
                        **req.__dict__,
                        "base_url": f"http://{host}:{port}",
                        "api_key": "offline-test-key",
                        "model": "deepseek-v4-flash",
                        "model_call_limit": 1,
                        "provider_extra_body": {
                            "chat_template_kwargs": {
                                "thinking": True,
                                "reasoning_effort": True,
                            }
                        },
                    }
                )

                outcome = ClaudeCodeAdapter(executable=executable).run(req)

                self.assertEqual(_LocalChatHandler.calls, 1)
                self.assertEqual(_LocalChatHandler.paths, ["/v1/chat/completions"])
                body = _LocalChatHandler.bodies[0]
                self.assertEqual(body["model"], req.model)
                self.assertLessEqual(int(body["max_tokens"]), 4096)
                self.assertIn("messages", body)
                self.assertIn("tools", body)
                self.assertNotIn("thinking", body)
                self.assertNotIn("context_management", body)
                self.assertNotIn("output_config", body)
                self.assertEqual(
                    body["chat_template_kwargs"],
                    {"thinking": True, "reasoning_effort": True},
                )
                self.assertEqual(
                    outcome.metadata["transport"],
                    "local_anthropic_messages_to_chat_bridge",
                )
                self.assertEqual(outcome.metadata["model_audit"], "verified")
                self.assertEqual(outcome.metadata["response_models"], [req.model])
                self.assertEqual(outcome.metadata["model_call_count"], 1)
                self.assertTrue((req.log_dir / "claude_chat_bridge.jsonl").is_file())
        finally:
            upstream.shutdown()
            upstream.server_close()
            thread.join(timeout=5)

    def test_usage_parsers_read_final_aggregate(self) -> None:
        claude = parse_claude_usage(
            '{"type":"assistant","usage":{"input_tokens":2}}\n'
            '{"type":"result","usage":{"input_tokens":100,"output_tokens":20,'
            '"cache_read_input_tokens":60},"total_cost_usd":0.12}\n'
        )
        codex = parse_codex_usage(
            '{"type":"turn.completed","usage":{"input_tokens":80,'
            '"output_tokens":12,"input_tokens_details":{"cached_tokens":48}}}\n'
        )
        self.assertEqual((claude.input_tokens, claude.output_tokens), (100, 20))
        self.assertEqual(claude.cache_read_tokens, 60)
        self.assertEqual(claude.reported_cost_usd, 0.12)
        self.assertEqual((codex.input_tokens, codex.output_tokens), (80, 12))
        self.assertEqual(codex.cache_read_tokens, 48)

    def test_synthetic_claude_messages_are_not_provider_models(self) -> None:
        transcript = (
            '{"type":"assistant","message":{"model":"<synthetic>"}}\n'
            '{"type":"assistant","message":{"model":"claude-sonnet-5"}}\n'
        )
        self.assertEqual(
            parse_claude_response_models(transcript),
            ["claude-sonnet-5"],
        )
        self.assertEqual(
            parse_claude_response_models(
                '{"type":"assistant","message":{"model":"<synthetic>"}}\n'
            ),
            [],
        )

    def test_claude_adapter_does_not_reject_synthetic_only_transcript(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            req = request(root)

            def fake_process(**kwargs):  # type: ignore[no-untyped-def]
                log_dir = kwargs["request"].log_dir
                log_dir.mkdir(parents=True, exist_ok=True)
                (log_dir / "stdout.jsonl").write_text(
                    '{"type":"assistant","message":{"model":"<synthetic>"}}\n',
                    encoding="utf-8",
                )
                return AdapterOutcome(
                    status="completed",
                    duration_sec=1,
                    output_path="output.xlsx",
                )

            with patch(
                "tableflow_bench.processing.adapters._run_process",
                side_effect=fake_process,
            ):
                outcome = ClaudeCodeAdapter(executable="claude.cmd").run(req)

            self.assertEqual(outcome.status, "completed")
            self.assertEqual(
                outcome.metadata["model_audit"],
                "unverifiable_no_provider_model",
            )
            self.assertEqual(outcome.metadata["response_models"], [])

    def test_provider_fatal_reason_classifies_quota_and_auth(self) -> None:
        self.assertEqual(provider_fatal_reason("令牌额度已用尽"), "quota_exhausted")
        self.assertEqual(
            provider_fatal_reason("401 Unauthorized"),
            "authentication_failed",
        )
        self.assertEqual(
            provider_fatal_reason("分组 kiro 下模型的可用渠道不存在（retry）"),
            "routing_unavailable",
        )
        self.assertEqual(
            provider_fatal_reason("system cpu overloaded (current: 94.2%)"),
            "provider_overloaded",
        )

    def test_our_adapter_surfaces_nested_sdk_quota_failure(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            req = request(Path(temporary))
            req.workspace.input_path.parent.mkdir(parents=True)
            req.workspace.output_path.parent.mkdir(parents=True)
            req.workspace.input_path.write_bytes(b"placeholder")

            def fake_process(**kwargs):  # type: ignore[no-untyped-def]
                result_path = kwargs["request"].log_dir / "sdk_result.json"
                result_path.write_text(
                    '{"success":false,"attempts":['
                    '{"payload_summary":"令牌额度已用尽"}]}\n',
                    encoding="utf-8",
                )
                return AdapterOutcome(
                    status="agent_failure",
                    duration_sec=1,
                    retryable=False,
                    error="processing done: success=False",
                )

            with patch(
                "tableflow_bench.processing.adapters._run_process",
                side_effect=fake_process,
            ):
                outcome = OurAdapter().run(req)
            self.assertEqual(outcome.status, "infra_failure")
            self.assertTrue(outcome.retryable)
            self.assertEqual(outcome.error, "Provider halted: quota_exhausted")

    def test_our_adapter_does_not_retry_completed_sdk_failure(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            req = request(Path(temporary))
            req.workspace.input_path.parent.mkdir(parents=True)
            req.workspace.output_path.parent.mkdir(parents=True)
            req.workspace.input_path.write_bytes(b"placeholder")

            def fake_process(**kwargs):  # type: ignore[no-untyped-def]
                result_path = kwargs["request"].log_dir / "sdk_result.json"
                result_path.write_text(
                    '{"success":false,"selected_attempt":null}\n',
                    encoding="utf-8",
                )
                return AdapterOutcome(
                    status="infra_failure",
                    duration_sec=1,
                    retryable=True,
                    error="processing done: success=False after an internally recovered 429",
                )

            with patch(
                "tableflow_bench.processing.adapters._run_process",
                side_effect=fake_process,
            ):
                outcome = OurAdapter().run(req)
            self.assertEqual(outcome.status, "agent_failure")
            self.assertFalse(outcome.retryable)

    def test_provider_query_interruption_is_not_a_completed_model_failure(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            req = request(Path(temporary))
            req.workspace.input_path.parent.mkdir(parents=True)
            req.workspace.output_path.parent.mkdir(parents=True)
            req.workspace.input_path.write_bytes(b"placeholder")

            def fake_process(**kwargs):
                result_path = kwargs["request"].log_dir / "sdk_result.json"
                result_path.write_text(json.dumps({
                    "success": False, "attempts": [],
                    "termination_report": {
                        "reason": "provider_request_recovery_exhausted",
                        "provider_request_event_count": 1,
                    },
                }), encoding="utf-8")
                return AdapterOutcome(status="agent_failure", duration_sec=1)

            with patch("tableflow_bench.processing.adapters._run_process", side_effect=fake_process):
                outcome = OurAdapter().run(req)
            self.assertEqual(outcome.status, "infra_failure")
            self.assertFalse(outcome.retryable)  # Whole-task replay is not safe recovery.
            self.assertEqual(outcome.metadata["operational_status"], "awaiting_diagnosis")
            self.assertEqual(outcome.metadata["last_execution_stage"], "provider_query")
            self.assertIsNone(outcome.output_path)

    def test_recovered_provider_history_does_not_override_model_completion(self) -> None:
        self.assertEqual(_runtime_recovery_facts({
            "success": True,
            "termination_report": {"reason": "provider_request_recovery_exhausted"},
        }), {})
        self.assertEqual(_runtime_recovery_facts({
            "success": False,
            "termination_report": {"reason": "model_completed"},
            "old_request_error": "provider_request_recovery_exhausted",
        }), {})

    def test_our_adapter_pauses_non_model_execution_interruption(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            req = request(Path(temporary))
            req.workspace.input_path.parent.mkdir(parents=True)
            req.workspace.output_path.parent.mkdir(parents=True)
            req.workspace.input_path.write_bytes(b"placeholder")

            def fake_process(**kwargs):  # type: ignore[no-untyped-def]
                result_path = kwargs["request"].log_dir / "sdk_result.json"
                result_path.write_text(
                    json.dumps({
                        "success": False,
                        "candidate_probe_report": {
                            "execution_count": 0,
                            "physical_execution_count": 1,
                            "physical_executions": [{
                                "logical_candidate_consumed": False,
                                "execution_event": {
                                    "stage": "admission_wait",
                                    "origin": "unknown",
                                    "code": "workbook_service_timeout",
                                    "state": "interrupted",
                                    "side_effects": "none",
                                    "recovery": "retry_same_request",
                                    "model_actionable": False,
                                },
                            }],
                        },
                    }),
                    encoding="utf-8",
                )
                return AdapterOutcome(
                    status="agent_failure", duration_sec=1,
                    retryable=False, error="processing done: success=False",
                )

            with patch(
                "tableflow_bench.processing.adapters._run_process",
                side_effect=fake_process,
            ):
                outcome = OurAdapter().run(req)

            self.assertEqual(outcome.status, "infra_failure")
            self.assertFalse(outcome.retryable)
            self.assertEqual(outcome.metadata["operational_status"], "awaiting_recovery")
            self.assertEqual(outcome.metadata["last_execution_stage"], "admission_wait")
            self.assertEqual(outcome.metadata["logical_candidate_count"], 0)
            self.assertEqual(outcome.metadata["physical_execution_count"], 1)

    def test_our_adapter_does_not_accept_artifact_without_submission_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            req = request(Path(temporary))
            req.workspace.input_path.parent.mkdir(parents=True)
            req.workspace.output_path.parent.mkdir(parents=True)
            req.workspace.input_path.write_bytes(b"placeholder")

            def fake_process(**kwargs):  # type: ignore[no-untyped-def]
                result_path = kwargs["request"].log_dir / "sdk_result.json"
                result_path.write_text(
                    '{"success":false,"selected_attempt":1}',
                    encoding="utf-8",
                )
                workbook = Workbook()
                workbook.active["A1"] = "partial"
                workbook.save(req.workspace.output_path)
                return AdapterOutcome(
                    status="completed",
                    duration_sec=1,
                    output_path=str(req.workspace.output_path),
                )

            with patch(
                "tableflow_bench.processing.adapters._run_process",
                side_effect=fake_process,
            ):
                outcome = OurAdapter().run(req)

            self.assertEqual(outcome.status, "agent_failure")
            self.assertIsNone(outcome.output_path)
            self.assertTrue(outcome.metadata["artifact_available"])
            self.assertFalse(outcome.metadata["explicit_submission"])
            self.assertEqual(
                outcome.metadata["completion_status"],
                "artifact_without_submission",
            )

    def test_our_adapter_keeps_explicit_submission_with_readable_artifact(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            req = request(Path(temporary))
            req.workspace.input_path.parent.mkdir(parents=True)
            req.workspace.output_path.parent.mkdir(parents=True)
            req.workspace.input_path.write_bytes(b"placeholder")

            def fake_process(**kwargs):  # type: ignore[no-untyped-def]
                result_path = kwargs["request"].log_dir / "sdk_result.json"
                result_path.write_text(
                    json.dumps(
                        {
                            "success": True,
                            "selected_attempt": 1,
                            "model_confirmed_submission": True,
                            "completion_action": {
                                "kind": "execute_script",
                                "selection_origin": "model",
                            },
                        }
                    ),
                    encoding="utf-8",
                )
                workbook = Workbook()
                workbook.active["A1"] = "complete"
                workbook.save(req.workspace.output_path)
                return AdapterOutcome(
                    status="completed",
                    duration_sec=1,
                    output_path=str(req.workspace.output_path),
                )

            with patch(
                "tableflow_bench.processing.adapters._run_process",
                side_effect=fake_process,
            ):
                outcome = OurAdapter().run(req)

            self.assertEqual(outcome.status, "completed")
            self.assertEqual(outcome.output_path, str(req.workspace.output_path))
            self.assertTrue(outcome.metadata["explicit_submission"])
            self.assertEqual(outcome.metadata["completion_status"], "delivered")

    def test_our_adapter_keeps_explicit_transport_halt_retryable(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            req = request(Path(temporary))
            req.workspace.input_path.parent.mkdir(parents=True)
            req.workspace.output_path.parent.mkdir(parents=True)
            req.workspace.input_path.write_bytes(b"placeholder")

            def fake_process(**kwargs):  # type: ignore[no-untyped-def]
                result_path = kwargs["request"].log_dir / "sdk_result.json"
                result_path.write_text(
                    '{"success":false,"selected_attempt":null}\n',
                    encoding="utf-8",
                )
                return AdapterOutcome(
                    status="infra_failure",
                    duration_sec=1,
                    retryable=True,
                    error="Provider transport halted: upstream_network_error",
                )

            with patch(
                "tableflow_bench.processing.adapters._run_process",
                side_effect=fake_process,
            ):
                outcome = OurAdapter().run(req)
            self.assertEqual(outcome.status, "infra_failure")
            self.assertTrue(outcome.retryable)


if __name__ == "__main__":
    unittest.main()
