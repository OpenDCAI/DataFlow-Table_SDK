from __future__ import annotations

import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests

from tableflow_bench.processing.codex_bridge import (
    CodexResponsesBridge,
    _BridgeCallState,
    _chat_assistant_message,
    chat_response_to_responses,
    responses_request_to_chat,
    responses_sse_events,
)


class _ChatHandler(BaseHTTPRequestHandler):
    calls = 0
    last_body: dict[str, object] | None = None

    def do_POST(self) -> None:  # noqa: N802
        type(self).calls += 1
        raw = self.rfile.read(int(self.headers.get("Content-Length", "0") or 0))
        type(self).last_body = json.loads(raw)
        payload = json.dumps(
            {
                "model": "claude-sonnet-5",
                "choices": [{"message": {"content": "done"}}],
                "usage": {"prompt_tokens": 7, "completion_tokens": 2},
            }
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: object) -> None:
        return


class _UnavailableChatHandler(BaseHTTPRequestHandler):
    calls = 0

    def do_POST(self) -> None:  # noqa: N802
        type(self).calls += 1
        self.rfile.read(int(self.headers.get("Content-Length", "0") or 0))
        payload = json.dumps(
            {"error": {"message": "分组 kiro 下模型的可用渠道不存在（retry）"}},
            ensure_ascii=False,
        ).encode("utf-8")
        self.send_response(500)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: object) -> None:
        return


class CodexBridgeTests(unittest.TestCase):
    def test_bridge_timing_snapshot_clips_to_adapter_window(self) -> None:
        bridge = CodexResponsesBridge(
            "http://127.0.0.1:1",
            model_call_limit=1,
        )
        self.assertIsInstance(bridge._call_state, _BridgeCallState)
        bridge._call_state.request_intervals = [(0.0, 20.0)]
        bridge._call_state.upstream_wait_seconds = 20.0

        snapshot = bridge.timing_snapshot((4.0, 16.0))

        self.assertEqual(snapshot["provider_wait_wall_seconds"], 12.0)
        self.assertEqual(snapshot["provider_request_interval_clipped_count"], 1)
        self.assertFalse(snapshot["provider_timing_complete"])

    def test_deepseek_extra_body_and_reasoning_history_are_preserved(self) -> None:
        message = _chat_assistant_message(
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "reasoning_content": "inspect before editing",
                            "tool_calls": [],
                        }
                    }
                ]
            }
        )
        self.assertEqual(message["reasoning_content"], "inspect before editing")

        _ChatHandler.last_body = None
        upstream = ThreadingHTTPServer(("127.0.0.1", 0), _ChatHandler)
        thread = threading.Thread(target=upstream.serve_forever, daemon=True)
        thread.start()
        host, port = upstream.server_address[:2]
        try:
            with CodexResponsesBridge(
                f"http://{host}:{port}",
                model_call_limit=1,
                upstream_extra_body={
                    "chat_template_kwargs": {
                        "thinking": True,
                        "reasoning_effort": True,
                    }
                },
            ) as bridge:
                response = requests.post(
                    bridge.base_url + "/v1/responses",
                    json={"model": "deepseek-v4-flash", "input": "work"},
                    timeout=5,
                )
                self.assertEqual(response.status_code, 200)
                self.assertGreater(bridge.upstream_wait_seconds, 0)
            self.assertEqual(
                (_ChatHandler.last_body or {})["chat_template_kwargs"],
                {"thinking": True, "reasoning_effort": True},
            )
        finally:
            upstream.shutdown()
            upstream.server_close()
            thread.join(timeout=5)

    def test_bridge_enforces_model_call_limit(self) -> None:
        _ChatHandler.calls = 0
        upstream = ThreadingHTTPServer(("127.0.0.1", 0), _ChatHandler)
        thread = threading.Thread(target=upstream.serve_forever, daemon=True)
        thread.start()
        host, port = upstream.server_address[:2]
        try:
            with CodexResponsesBridge(
                f"http://{host}:{port}", model_call_limit=2
            ) as bridge:
                url = bridge.base_url + "/v1/responses"
                payload = {"model": "claude-sonnet-5", "input": "work"}
                first = requests.post(url, json=payload, timeout=5)
                second = requests.post(url, json=payload, timeout=5)
                rejected = requests.post(url, json=payload, timeout=5)
                self.assertEqual((first.status_code, second.status_code), (200, 200))
                self.assertEqual(rejected.status_code, 400)
                self.assertEqual(bridge.model_call_count, 2)
                self.assertTrue(bridge.call_limit_reached)
                self.assertEqual(
                    (bridge.usage.input_tokens, bridge.usage.output_tokens),
                    (14, 4),
                )
        finally:
            upstream.shutdown()
            upstream.server_close()
            thread.join(timeout=5)
        self.assertEqual(_ChatHandler.calls, 2)

    def test_bridge_stops_after_first_unavailable_route_response(self) -> None:
        _UnavailableChatHandler.calls = 0
        upstream = ThreadingHTTPServer(("127.0.0.1", 0), _UnavailableChatHandler)
        thread = threading.Thread(target=upstream.serve_forever, daemon=True)
        thread.start()
        host, port = upstream.server_address[:2]
        try:
            with CodexResponsesBridge(
                f"http://{host}:{port}", model_call_limit=50
            ) as bridge:
                response = requests.post(
                    bridge.base_url + "/v1/responses",
                    json={"model": "claude-sonnet-5", "input": "work"},
                    timeout=5,
                )
                self.assertEqual(response.status_code, 500)
                self.assertEqual(_UnavailableChatHandler.calls, 1)
                self.assertIn(
                    "可用渠道不存在", bridge.operational_halt_reason or ""
                )
        finally:
            upstream.shutdown()
            upstream.server_close()
            thread.join(timeout=5)

    def test_responses_request_maps_messages_tools_and_outputs(self) -> None:
        converted = responses_request_to_chat(
            {
                "model": "claude-sonnet-5",
                "instructions": "Use tools when needed.",
                "input": [
                    {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "Inspect it"}],
                    },
                    {
                        "type": "function_call",
                        "call_id": "call_1",
                        "name": "shell",
                        "arguments": '{"cmd":"dir"}',
                    },
                    {
                        "type": "function_call_output",
                        "call_id": "call_1",
                        "output": "input.xlsx",
                    },
                ],
                "tools": [
                    {
                        "type": "function",
                        "name": "shell",
                        "description": "Run a command",
                        "parameters": {"type": "object"},
                    }
                ],
            }
        )
        self.assertEqual(converted["messages"][0]["role"], "system")
        self.assertEqual(converted["messages"][2]["tool_calls"][0]["id"], "call_1")
        self.assertEqual(converted["messages"][3]["role"], "tool")
        self.assertEqual(converted["tools"][0]["function"]["name"], "shell")

    def test_chat_tool_call_maps_to_responses_sse(self) -> None:
        response = chat_response_to_responses(
            {"model": "claude-sonnet-5", "tools": []},
            {
                "model": "claude-sonnet-5",
                "choices": [
                    {
                        "message": {
                            "tool_calls": [
                                {
                                    "id": "call_7",
                                    "type": "function",
                                    "function": {
                                        "name": "shell",
                                        "arguments": '{"cmd":"dir"}',
                                    },
                                }
                            ]
                        }
                    }
                ],
                "usage": {
                    "prompt_tokens": 10,
                    "completion_tokens": 4,
                    "total_tokens": 14,
                },
            },
        )
        call = response["output"][0]
        self.assertEqual((call["type"], call["call_id"]), ("function_call", "call_7"))
        self.assertEqual(response["usage"]["total_tokens"], 14)
        event_names = [name for name, _event in responses_sse_events(response)]
        self.assertIn("response.function_call_arguments.done", event_names)
        self.assertEqual(event_names[-1], "response.completed")

    def test_previous_response_history_is_replayed_for_tool_output(self) -> None:
        previous = [
            {"role": "system", "content": "Old instructions"},
            {"role": "user", "content": "Inspect the workbook"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "shell", "arguments": '{"cmd":"dir"}'},
                    }
                ],
            },
        ]
        converted = responses_request_to_chat(
            {
                "model": "claude-sonnet-5",
                "instructions": "Current instructions",
                "previous_response_id": "resp_1",
                "input": [
                    {
                        "type": "function_call_output",
                        "call_id": "call_1",
                        "output": "input.xlsx",
                    }
                ],
            },
            previous_messages=previous,
        )

        messages = converted["messages"]
        self.assertEqual(messages[0]["content"], "Current instructions")
        self.assertEqual(messages[2]["tool_calls"][0]["id"], "call_1")
        self.assertEqual(messages[3]["tool_call_id"], "call_1")

    def test_assistant_text_and_tool_call_are_coalesced_before_tool_output(self) -> None:
        converted = responses_request_to_chat(
            {
                "model": "claude-sonnet-5",
                "input": [
                    {
                        "type": "function_call",
                        "call_id": "call_1",
                        "name": "shell",
                        "arguments": '{"cmd":"dir"}',
                    },
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "Checking files"}],
                    },
                    {
                        "type": "function_call_output",
                        "call_id": "call_1",
                        "output": "input.xlsx",
                    },
                ],
            }
        )

        assistant, tool = converted["messages"]
        self.assertEqual(assistant["content"], "Checking files")
        self.assertEqual(assistant["tool_calls"][0]["id"], "call_1")
        self.assertEqual(tool["tool_call_id"], "call_1")


if __name__ == "__main__":
    unittest.main()
