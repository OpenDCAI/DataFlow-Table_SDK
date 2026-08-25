from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit
from unittest.mock import patch

from tableflow_bench.processing.adapters import (
    ClaudeCodeAdapter,
    CodexAdapter,
    OurAdapter,
    build_claude_command,
    build_codex_command,
    parse_claude_usage,
    parse_claude_response_models,
    parse_codex_usage,
    provider_fatal_reason,
    resolve_cli,
    _apply_model_call_limit,
    _run_process,
    _write_codex_catalog,
)
from tableflow_bench.processing.contracts import (
    AdapterOutcome,
    AdapterRequest,
    PublicTaskCase,
    PublicWorkspace,
    UsageMetrics,
)


def request(root: Path) -> AdapterRequest:
    workspace = PublicWorkspace(
        root=root,
        input_path=root / "input" / "input.xlsx",
        output_path=root / "output" / "output.xlsx",
    )
    case = PublicTaskCase(
        instruction="Complete the model.",
        opaque_id="task-public-id",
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


class _LocalChatHandler(BaseHTTPRequestHandler):
    calls = 0

    def do_POST(self) -> None:  # noqa: N802
        type(self).calls += 1
        self.rfile.read(int(self.headers.get("Content-Length", "0") or 0))
        payload = json.dumps(
            {
                "model": "claude-sonnet-5",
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
            codex_homes: list[str] = []
            claude_base_urls: list[str] = []

            def fake_process(**kwargs):  # type: ignore[no-untyped-def]
                captured.append(kwargs["stdin_text"])
                if kwargs["agent"] == "our":
                    our_commands.append(kwargs["command"])
                if kwargs["agent"] == "claude_code":
                    claude_base_urls.append(kwargs["env"]["ANTHROPIC_BASE_URL"])
                if kwargs["agent"] == "codex":
                    codex_homes.append(kwargs["env"]["CODEX_HOME"])
                return AdapterOutcome(status="agent_failure", duration_sec=0)

            with patch(
                "tableflow_bench.processing.adapters._run_process",
                side_effect=fake_process,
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
            self.assertEqual(captured, [None, req.prompt, req.prompt])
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

    def test_real_codex_cli_request_keeps_only_bundled_system_skills(self) -> None:
        try:
            executable = resolve_cli("codex")
        except FileNotFoundError:
            self.skipTest("Codex CLI is not installed")

        _LocalChatHandler.calls = 0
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
