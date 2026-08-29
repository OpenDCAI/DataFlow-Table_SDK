import importlib.util
from pathlib import Path


_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "codex_responses_proxy.py"
_SPEC = importlib.util.spec_from_file_location("codex_responses_proxy", _SCRIPT)
assert _SPEC and _SPEC.loader
proxy = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(proxy)


def test_responses_function_history_converts_to_chat_messages():
    payload = {
        "instructions": "Use tools.",
        "input": [
            {"role": "user", "content": [{"type": "input_text", "text": "Read the file"}]},
            {"type": "function_call", "call_id": "call-1", "name": "shell", "arguments": '{"command":"pwd"}'},
            {"type": "function_call_output", "call_id": "call-1", "output": "workspace"},
        ],
    }

    messages = proxy.to_messages(payload)

    assert messages[0] == {"role": "system", "content": "Use tools."}
    assert messages[1] == {"role": "user", "content": "Read the file"}
    assert messages[2]["tool_calls"][0]["function"]["name"] == "shell"
    assert messages[3] == {"role": "tool", "tool_call_id": "call-1", "content": "workspace"}


def test_chat_function_call_converts_to_responses_item():
    chat = {
        "choices": [
            {
                "message": {
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call-1",
                            "type": "function",
                            "function": {"name": "shell", "arguments": '{"command":"pwd"}'},
                        }
                    ],
                }
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
    }

    response = proxy.to_response(chat, "model", {"shell": "function"})

    assert response["output_text"] == ""
    assert response["output"][0] == {
        "id": response["output"][0]["id"],
        "type": "function_call",
        "status": "completed",
        "call_id": "call-1",
        "name": "shell",
        "arguments": '{"command":"pwd"}',
    }


def test_responses_tools_convert_to_chat_function_schema():
    tools, source_types = proxy.to_chat_tools(
        {
            "tools": [
                {
                    "type": "function",
                    "name": "shell",
                    "description": "Run a command",
                    "parameters": {"type": "object", "properties": {"command": {"type": "string"}}},
                }
            ]
        }
    )

    assert source_types == {"shell": "function"}
    assert tools[0]["function"]["name"] == "shell"
    assert "command" in tools[0]["function"]["parameters"]["properties"]


def test_usage_metadata_ignores_null_content_in_tool_call_history():
    payload = {
        "input": [
            {
                "role": "user",
                "content": "Benchmark experiment: dabench/codex/model/task-1/trial-1\nTable directory: /tmp/task-1",
            },
            {"type": "function_call", "call_id": "call-1", "name": "shell", "arguments": "{}"},
            {"type": "function_call_output", "call_id": "call-1", "output": "done"},
        ]
    }

    assert proxy._task_id(payload) == "task-1"
    assert proxy._experiment_key(payload) == "dabench/codex/model/task-1/trial-1"
