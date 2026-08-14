"""Small local Responses-to-Chat adapter for the evaluation Codex process.

The evaluation gateway exposes `/v1/chat/completions`, while Codex 0.147
speaks `/v1/responses`. This adapter is benchmark-only and never changes the
SDK or the user's global Codex configuration.
"""

from __future__ import annotations

import argparse
import json
import os
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import requests


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(_text(item.get("text", item.get("content", "")) if isinstance(item, dict) else item) for item in content)
    if isinstance(content, dict):
        return _text(content.get("text", content.get("content", "")))
    return str(content or "")


def to_messages(payload: dict[str, Any]) -> list[dict[str, str]]:
    value = payload.get("input", payload.get("messages", ""))
    if isinstance(value, str):
        return [{"role": "user", "content": value}]
    messages: list[dict[str, str]] = []
    for item in value or []:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role", "user"))
        content = _text(item.get("content", item.get("input", "")))
        if content:
            messages.append({"role": role if role in {"system", "user", "assistant"} else "user", "content": content})
    return messages or [{"role": "user", "content": ""}]


def to_response(chat: dict[str, Any], model: str) -> dict[str, Any]:
    choice = (chat.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    text = _text(message.get("content", ""))
    usage = chat.get("usage") or {}
    response_id = "resp_" + uuid.uuid4().hex
    return {
        "id": response_id,
        "object": "response",
        "created_at": int(time.time()),
        "status": "completed",
        "model": model,
        "output": [{"id": "msg_" + uuid.uuid4().hex, "type": "message", "status": "completed", "role": "assistant", "content": [{"type": "output_text", "text": text, "annotations": []}]}],
        "output_text": text,
        "usage": {"input_tokens": int(usage.get("prompt_tokens", 0) or 0), "output_tokens": int(usage.get("completion_tokens", 0) or 0), "total_tokens": int(usage.get("total_tokens", 0) or 0)},
    }


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args: Any) -> None:
        return

    def do_POST(self) -> None:  # noqa: N802
        if self.path.rstrip("/") != "/v1/responses":
            self.send_error(404)
            return
        length = int(self.headers.get("content-length", "0"))
        payload = json.loads(self.rfile.read(length) or b"{}")
        base = os.environ["TABLE_API_URL"].rstrip("/")
        headers = {"Authorization": f"Bearer {os.environ['TABLE_API_KEY']}", "Content-Type": "application/json"}
        body = {"model": payload.get("model", "claude-sonnet-5"), "messages": to_messages(payload), "max_tokens": payload.get("max_output_tokens", 4096), "temperature": payload.get("temperature", 0)}
        answer = requests.post(base + "/v1/chat/completions", headers=headers, json=body, timeout=900)
        answer.raise_for_status()
        response = to_response(answer.json(), str(body["model"]))
        if payload.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            text = response["output_text"]
            events = [
                {"type": "response.created", "response": {key: value for key, value in response.items() if key not in {"output", "output_text"}}},
                {"type": "response.output_item.added", "item": response["output"][0], "output_index": 0},
                {"type": "response.content_part.added", "part": response["output"][0]["content"][0], "item_id": response["output"][0]["id"], "output_index": 0, "content_index": 0},
                {"type": "response.output_text.delta", "delta": text, "item_id": response["output"][0]["id"], "output_index": 0, "content_index": 0},
                {"type": "response.output_text.done", "text": text, "item_id": response["output"][0]["id"], "output_index": 0, "content_index": 0},
                {"type": "response.content_part.done", "part": response["output"][0]["content"][0], "item_id": response["output"][0]["id"], "output_index": 0, "content_index": 0},
                {"type": "response.output_item.done", "item": response["output"][0], "output_index": 0},
                {"type": "response.completed", "response": response},
            ]
            for event in events:
                self.wfile.write(f"data: {json.dumps(event, ensure_ascii=False)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")
            return
        encoded = json.dumps(response, ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=18765)
    args = parser.parse_args()
    if not os.environ.get("TABLE_API_URL") or not os.environ.get("TABLE_API_KEY"):
        parser.error("TABLE_API_URL and TABLE_API_KEY are required")
    ThreadingHTTPServer(("127.0.0.1", args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
