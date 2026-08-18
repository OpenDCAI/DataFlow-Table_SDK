from tableflow_bench.processing.stream_bridge import _messages_events, _responses_events


def test_responses_events_preserve_function_call_and_usage() -> None:
    response = {
        "id": "resp_1",
        "status": "completed",
        "output": [
            {
                "id": "call_1",
                "type": "function_call",
                "name": "shell",
                "arguments": '{"command":"echo ok"}',
                "call_id": "call_1",
            }
        ],
        "usage": {"input_tokens": 12, "output_tokens": 4},
    }

    events = _responses_events(response)

    assert events[0][0] == "response.created"
    assert any(name == "response.function_call_arguments.done" for name, _ in events)
    assert events[-1][0] == "response.completed"
    assert events[-1][1]["response"]["usage"] == response["usage"]


def test_messages_events_preserve_tool_input_stop_reason_and_usage() -> None:
    message = {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "content": [{"type": "tool_use", "id": "tool_1", "name": "Bash", "input": {"command": "echo ok"}}],
        "stop_reason": "tool_use",
        "stop_sequence": None,
        "usage": {"input_tokens": 20, "output_tokens": 6},
    }

    events = _messages_events(message)

    assert events[0][0] == "message_start"
    delta = next(event for name, event in events if name == "content_block_delta")
    assert delta["delta"]["partial_json"] == '{"command":"echo ok"}'
    message_delta = next(event for name, event in events if name == "message_delta")
    assert message_delta["delta"]["stop_reason"] == "tool_use"
    assert message_delta["usage"]["output_tokens"] == 6
    assert events[-1][0] == "message_stop"
