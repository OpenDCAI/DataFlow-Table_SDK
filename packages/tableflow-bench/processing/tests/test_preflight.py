from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tableflow_bench.processing.preflight import (
    _parse_sse,
    _parse_version,
    _probe_claude_code,
    run_preflight,
)


class PreflightTests(unittest.TestCase):
    def test_version_parser_accepts_cli_labels(self) -> None:
        self.assertEqual(_parse_version("2.1.233 (Claude Code)"), (2, 1, 233))
        self.assertEqual(_parse_version("codex-cli 0.147.0"), (0, 147, 0))

    def test_parse_messages_sse_merges_start_and_delta_usage(self) -> None:
        transcript = """event: message_start
data: {"type":"message_start","message":{"model":"claude-sonnet-5","usage":{"input_tokens":11}}}

event: message_delta
data: {"type":"message_delta","usage":{"output_tokens":7}}

event: message_stop
data: {"type":"message_stop"}

"""
        parsed = _parse_sse(transcript)
        self.assertEqual(
            parsed["events"],
            ["message_delta", "message_start", "message_stop"],
        )
        self.assertEqual(parsed["usage"], {"input_tokens": 11, "output_tokens": 7})
        self.assertEqual(parsed["models"], ["claude-sonnet-5"])

    def test_parse_responses_sse_uses_json_event_types(self) -> None:
        transcript = """data: {"type":"response.created","response":{"id":"r_1","model":"claude-sonnet-5"}}

data: {"type":"response.completed","response":{"usage":{"input_tokens":5,"output_tokens":2,"total_tokens":7}}}

data: [DONE]

"""
        parsed = _parse_sse(transcript)
        self.assertEqual(parsed["events"], ["response.completed", "response.created"])
        self.assertEqual(parsed["usage"]["total_tokens"], 7)
        self.assertEqual(parsed["models"], ["claude-sonnet-5"])

    def test_synthetic_sse_model_is_not_a_mismatch(self) -> None:
        parsed = _parse_sse(
            'data: {"type":"response.created",'
            '"response":{"model":"<synthetic>"}}\n\n'
            'data: [DONE]\n\n'
        )
        self.assertEqual(parsed["models"], [])

    def test_claude_preflight_allows_synthetic_only_model_metadata(self) -> None:
        completed = subprocess.CompletedProcess(
            args=["claude"],
            returncode=0,
            stdout='{"type":"assistant","message":{"model":"<synthetic>"}}\n',
            stderr="",
        )
        with patch(
            "tableflow_bench.processing.preflight.subprocess.run",
            return_value=completed,
        ):
            report = _probe_claude_code(
                executable="claude",
                base_url="https://gateway.example",
                api_key="secret",
                model="claude-sonnet-5",
                timeout_sec=5,
            )
        self.assertTrue(report["ok"])
        self.assertEqual(report["response_models"], [])
        self.assertEqual(report["model_audit"], "unverifiable_no_provider_model")

    def test_claude_preflight_still_rejects_genuine_model_mismatch(self) -> None:
        completed = subprocess.CompletedProcess(
            args=["claude"],
            returncode=0,
            stdout='{"type":"assistant","message":{"model":"other-model"}}\n',
            stderr="",
        )
        with patch(
            "tableflow_bench.processing.preflight.subprocess.run",
            return_value=completed,
        ):
            report = _probe_claude_code(
                executable="claude",
                base_url="https://gateway.example",
                api_key="secret",
                model="claude-sonnet-5",
                timeout_sec=5,
            )
        self.assertFalse(report["ok"])
        self.assertEqual(report["error"], "Claude Code response model mismatch")

    def test_claude_preflight_does_not_hide_synthetic_quota_failures(self) -> None:
        completed = subprocess.CompletedProcess(
            args=["claude"],
            returncode=0,
            stdout=(
                '{"type":"assistant","message":{"model":"<synthetic>",'
                '"content":[{"text":"Failed to authenticate: token quota exhausted"}]}}\n'
            ),
            stderr="",
        )
        with patch(
            "tableflow_bench.processing.preflight.subprocess.run",
            return_value=completed,
        ):
            report = _probe_claude_code(
                executable="claude",
                base_url="https://gateway.example",
                api_key="secret",
                model="claude-sonnet-5",
                timeout_sec=5,
            )
        self.assertFalse(report["ok"])
        self.assertEqual(report["error"], "Claude Code preflight provider failure: quota_exhausted")

    def test_our_only_preflight_does_not_require_cli_or_responses(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "preflight.json"
            with patch(
                "tableflow_bench.processing.preflight._request_json",
                return_value={"data": [{"id": "claude-sonnet-5"}]},
            ), patch(
                "tableflow_bench.processing.preflight._timed_sse_probe",
                side_effect=(
                    {
                        "ok": True,
                        "latency_sec": 0.1,
                        "models": ["claude-sonnet-5"],
                        "usage": {"cache_creation_input_tokens": 1200},
                    },
                    {
                        "ok": True,
                        "latency_sec": 0.1,
                        "models": ["claude-sonnet-5"],
                        "usage": {"cache_read_input_tokens": 1200},
                    },
                ),
            ):
                report = run_preflight(
                    base_url="https://gateway.example",
                    api_key="secret",
                    model="claude-sonnet-5",
                    output_path=output,
                    backends=("our",),
                )
            self.assertTrue(report["ready"])
            self.assertEqual(set(report["protocols"]), {"anthropic_messages"})
            self.assertEqual(report["cli_versions"], {})
            saved = json.loads(output.read_text(encoding="utf-8"))
            self.assertNotIn("secret", json.dumps(saved))


if __name__ == "__main__":
    unittest.main()
