"""Local bridge: OpenAI Responses API → zcloud chat/completions.

Codex (>= 0.135) only speaks wire_api="responses" for custom providers, but the
zcloud gateway does not implement the Responses API. This bridge accepts
Responses requests on localhost and forwards them as chat/completions,
translating both directions including tool calls:

  Responses request                          chat/completions request
  ---------------------------------------------------------------
  instructions                                → system message
  input[].content[].input_text                → user/assistant message text
  input[] function_call_output                → tool role message
  tools[] (function)                          → tools[] (function)
  tool_choice                                 → tool_choice

  chat/completions SSE                        Responses SSE
  ---------------------------------------------------------------
  delta.content                               → response.output_text.delta
  delta.tool_calls[].function.name/arguments  → function_call item events
  finish_reason=tool_calls                    → response.completed (with function_call items)
  finish_reason=stop                          → response.completed (message item)
  usage                                       → response.completed usage

The bridge keeps a token-usage ledger exposed at GET /_usage for cost
accounting by the codex harness.
"""
import json
import os
import sys
import time
import uuid

import requests
from flask import Flask, Response, request

UPSTREAM = os.environ.get(
    "DS_BRIDGE_UPSTREAM", "http://39.96.222.203:3000/v1/chat/completions"
)
PORT = int(os.environ.get("DS_BRIDGE_PORT", "18099"))
app = Flask(__name__)

USAGE_LEDGER = []


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


# ---------------------------------------------------------------------------
# Request translation: Responses → chat/completions
# ---------------------------------------------------------------------------

def _responses_input_to_messages(body: dict) -> list[dict]:
    """Convert the Responses `input` array into chat messages.

    Handles: plain strings, user/assistant message items (with input_text /
    output_text content), and function_call / function_call_output items that
    codex emits when it runs tools.
    """
    instructions = body.get("instructions") or ""
    messages: list[dict] = []
    if instructions:
        messages.append({"role": "system", "content": instructions})

    input_items = body.get("input")
    if isinstance(input_items, str):
        messages.append({"role": "user", "content": input_items})
        return messages
    if not isinstance(input_items, list):
        messages.append({"role": "user", "content": "Reply OK"})
        return messages

    # Tool results must be attached as tool messages right after their call.
    pending_tool_calls: dict[str, dict] = {}

    for item in input_items:
        if isinstance(item, str):
            messages.append({"role": "user", "content": item})
            continue
        if not isinstance(item, dict):
            continue
        itype = item.get("type")
        if itype == "function_call":
            # An assistant tool invocation emitted by codex in prior turns.
            messages.append({
                "role": "assistant",
                "content": item.get("content") or None,
                "tool_calls": [{
                    "id": item.get("call_id") or item.get("id") or f"call_{uuid.uuid4().hex[:8]}",
                    "type": "function",
                    "function": {
                        "name": item.get("name", ""),
                        "arguments": item.get("arguments") or "{}",
                    },
                }],
            })
        elif itype == "function_call_output":
            call_id = item.get("call_id") or ""
            output = item.get("output")
            if isinstance(output, dict):
                output = json.dumps(output, ensure_ascii=False)
            messages.append({
                "role": "tool",
                "tool_call_id": call_id,
                "content": str(output or ""),
            })
        elif itype == "reasoning":
            continue  # opaque reasoning items are not translatable
        else:
            # message items (role user/assistant/system/developer)
            role = item.get("role") or "user"
            if role == "developer":
                role = "system"
            content = item.get("content")
            texts: list[str] = []
            if isinstance(content, str):
                texts.append(content)
            elif isinstance(content, list):
                for c in content:
                    if isinstance(c, dict) and c.get("type") in (
                        "input_text", "output_text", "text",
                    ):
                        texts.append(c.get("text") or "")
            if texts:
                messages.append({"role": role, "content": "\n".join(texts)})
    if not messages or all(m["role"] == "system" for m in messages):
        messages.append({"role": "user", "content": "Reply OK"})
    return messages


def _responses_tools_to_chat(body: dict) -> list[dict]:
    tools = []
    for tool in body.get("tools") or []:
        if not isinstance(tool, dict):
            continue
        if tool.get("type") == "function":
            fn = tool.get("function") or {}
            tools.append({
                "type": "function",
                "function": {
                    "name": fn.get("name") or tool.get("name") or "",
                    "description": fn.get("description") or tool.get("description") or "",
                    "parameters": fn.get("parameters")
                    or tool.get("parameters")
                    or {"type": "object", "properties": {}},
                },
            })
    return tools


# ---------------------------------------------------------------------------
# Response translation: chat/completions SSE → Responses SSE
# ---------------------------------------------------------------------------

@app.route("/v1/responses", methods=["POST"])
def responses():
    body = request.get_json(force=True)
    messages = _responses_input_to_messages(body)
    tools = _responses_tools_to_chat(body)

    upstream_body: dict = {
        "model": body.get("model", "claude-sonnet-5"),
        "messages": messages,
        "stream": True,
        "max_tokens": body.get("max_output_tokens") or 16384,
    }
    if tools:
        upstream_body["tools"] = tools
        upstream_body["tool_choice"] = body.get("tool_choice") or "auto"
    if body.get("parallel_tool_calls") is not None:
        upstream_body["parallel_tool_calls"] = bool(body.get("parallel_tool_calls"))

    headers = {
        "Authorization": request.headers.get("Authorization")
        or ("Bearer " + request.headers.get("X-Bridge-Key", "")),
        "Content-Type": "application/json",
    }
    rid = "resp_" + uuid.uuid4().hex[:24]
    model_name = body.get("model", "claude-sonnet-5")

    def generate():
        yield _sse("response.created", {
            "type": "response.created",
            "response": {"id": rid, "object": "response",
                         "created_at": int(time.time()), "status": "in_progress",
                         "model": model_name},
        })
        yield _sse("response.in_progress", {
            "type": "response.in_progress",
            "response": {"id": rid, "object": "response",
                         "created_at": int(time.time()), "status": "in_progress",
                         "model": model_name},
        })

        text_acc = ""
        text_item_open = False
        # tool_calls accumulation: index → {id, name, arguments}
        tool_acc: dict[int, dict] = {}
        tool_items_open = set()
        usage_upstream: dict = {}
        finish_reason = None

        def open_text_item():
            nonlocal text_item_open
            if not text_item_open:
                text_item_open = True
                return (
                    _sse("response.output_item.added", {
                        "type": "response.output_item.added", "output_index": 0,
                        "item": {"type": "message", "id": "item_msg_0",
                                 "status": "in_progress", "role": "assistant",
                                 "content": []},
                    })
                    + _sse("response.content_part.added", {
                        "type": "response.content_part.added", "item_id": "item_msg_0",
                        "output_index": 0, "content_index": 0,
                        "part": {"type": "output_text", "text": "", "annotations": []},
                    })
                )
            return ""

        try:
            with requests.post(
                UPSTREAM, json=upstream_body, headers=headers,
                stream=True, timeout=600,
            ) as r:
                if r.status_code != 200:
                    try:
                        err = b"".join(r.iter_content(1024))[:500].decode("utf-8", "replace")
                    except Exception:
                        err = ""
                    yield _sse("response.failed", {
                        "type": "response.failed",
                        "response": {"id": rid, "error": {"code": "upstream_error",
                                                          "message": f"HTTP {r.status_code}: {err}"}},
                    })
                    return
                for line in r.iter_lines():
                    if not line:
                        continue
                    text = line.decode("utf-8", "replace")
                    if not text.startswith("data:"):
                        continue
                    data = text[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data)
                    except ValueError:
                        continue
                    u = chunk.get("usage")
                    if isinstance(u, dict) and u:
                        usage_upstream = u
                    choices = chunk.get("choices") or []
                    if not choices:
                        continue
                    choice = choices[0]
                    delta = choice.get("delta") or {}
                    finish_reason = choice.get("finish_reason") or finish_reason

                    piece = delta.get("content")
                    if piece:
                        out = open_text_item()
                        if out:
                            yield out
                        text_acc += piece
                        yield _sse("response.output_text.delta", {
                            "type": "response.output_text.delta",
                            "item_id": "item_msg_0", "output_index": 0,
                            "content_index": 0, "delta": piece,
                        })

                    # Tool call deltas.
                    for tc in delta.get("tool_calls") or []:
                        idx = int(tc.get("index") or 0)
                        fn = tc.get("function") or {}
                        entry = tool_acc.setdefault(idx, {
                            "id": tc.get("id") or f"call_{uuid.uuid4().hex[:8]}",
                            "name": "", "arguments": "",
                        })
                        if tc.get("id"):
                            entry["id"] = tc["id"]
                        if fn.get("name"):
                            entry["name"] += fn["name"]
                        if fn.get("arguments"):
                            entry["arguments"] += fn["arguments"]
        except requests.RequestException as exc:
            yield _sse("response.failed", {
                "type": "response.failed",
                "response": {"id": rid, "error": {"code": "network_error",
                                                  "message": str(exc)[:500]}},
            })
            return

        output_items = []
        if text_item_open:
            yield _sse("response.output_text.done", {
                "type": "response.output_text.done", "item_id": "item_msg_0",
                "output_index": 0, "content_index": 0, "text": text_acc,
            })
            yield _sse("response.content_part.done", {
                "type": "response.content_part.done", "item_id": "item_msg_0",
                "output_index": 0, "content_index": 0,
                "part": {"type": "output_text", "text": text_acc, "annotations": []},
            })
            yield _sse("response.output_item.done", {
                "type": "response.output_item.done", "output_index": 0,
                "item": {"type": "message", "id": "item_msg_0", "status": "completed",
                         "role": "assistant",
                         "content": [{"type": "output_text", "text": text_acc,
                                      "annotations": []}]},
            })
            output_items.append({"type": "message", "id": "item_msg_0",
                                 "status": "completed", "role": "assistant",
                                 "content": [{"type": "output_text", "text": text_acc,
                                              "annotations": []}]})

        # Emit completed function_call items (one per accumulated tool call).
        for idx in sorted(tool_acc):
            entry = tool_acc[idx]
            item_id = f"item_fn_{idx}"
            yield _sse("response.output_item.added", {
                "type": "response.output_item.added",
                "output_index": len(output_items),
                "item": {"type": "function_call", "id": item_id,
                         "call_id": entry["id"], "name": entry["name"],
                         "arguments": entry["arguments"], "status": "in_progress"},
            })
            yield _sse("response.output_item.done", {
                "type": "response.output_item.done",
                "output_index": len(output_items),
                "item": {"type": "function_call", "id": item_id,
                         "call_id": entry["id"], "name": entry["name"],
                         "arguments": entry["arguments"], "status": "completed"},
            })
            output_items.append({"type": "function_call", "id": item_id,
                                 "call_id": entry["id"], "name": entry["name"],
                                 "arguments": entry["arguments"], "status": "completed"})

        try:
            USAGE_LEDGER.append({
                "prompt_tokens": int(usage_upstream.get("prompt_tokens") or 0),
                "completion_tokens": int(usage_upstream.get("completion_tokens") or 0),
                "cached_tokens": int(
                    (usage_upstream.get("prompt_tokens_details") or {}).get("cached_tokens") or 0
                ),
            })
        except Exception:
            pass

        pt = usage_upstream.get("prompt_tokens_details") or {}
        ct = usage_upstream.get("completion_tokens_details") or {}
        usage = {
            "input_tokens": int(usage_upstream.get("prompt_tokens") or 0),
            "output_tokens": int(usage_upstream.get("completion_tokens") or 0),
            "total_tokens": int(usage_upstream.get("total_tokens") or 0),
            "input_tokens_details": {"cached_tokens": int(pt.get("cached_tokens") or 0)},
            "output_tokens_details": {"reasoning_tokens": int(ct.get("reasoning_tokens") or 0)},
        }
        yield _sse("response.completed", {
            "type": "response.completed",
            "response": {
                "id": rid, "object": "response", "created_at": int(time.time()),
                "status": "completed", "model": model_name,
                "output": output_items,
                "usage": usage,
            },
        })

    return Response(generate(), content_type="text/event-stream")


@app.route("/_usage", methods=["GET"])
def usage_ledger():
    return {
        "requests": len(USAGE_LEDGER),
        "total": {
            "prompt_tokens": sum(u["prompt_tokens"] for u in USAGE_LEDGER),
            "completion_tokens": sum(u["completion_tokens"] for u in USAGE_LEDGER),
            "cached_tokens": sum(u["cached_tokens"] for u in USAGE_LEDGER),
        },
    }


if __name__ == "__main__":
    print(f"codex bridge listening on 127.0.0.1:{PORT} → {UPSTREAM}",
          file=sys.stderr, flush=True)
    app.run(host="127.0.0.1", port=PORT, threaded=True)
