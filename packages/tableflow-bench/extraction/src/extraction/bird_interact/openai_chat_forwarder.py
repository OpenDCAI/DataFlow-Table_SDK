"""Local-only OpenAI Chat Completions forwarder for evaluator services.

Some evaluator services run inside WSL while a provider only accepts TLS
connections from the Windows host.  This transport shim keeps the OpenAI
wire protocol intact and only forwards an explicit model allowlist.  It never
logs request bodies or authorization headers.
"""

from __future__ import annotations

import argparse
import os
import time
from collections.abc import Mapping, Sequence
from typing import Any

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Request, Response

from .usage_ledger import append_usage_event


def create_app(
    *,
    upstream_base: str,
    api_key: str,
    allowed_models: Sequence[str],
    request_timeout_seconds: float = 600.0,
) -> FastAPI:
    """Create a narrow local proxy for OpenAI-compatible chat requests."""

    upstream = upstream_base.rstrip("/")
    models = tuple(dict.fromkeys(str(model) for model in allowed_models if model))
    if not upstream or not api_key or not models:
        raise ValueError("An upstream, API key, and at least one model are required.")
    if request_timeout_seconds <= 0:
        raise ValueError("request_timeout_seconds must be positive.")

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/v1/models")
    async def list_models() -> dict[str, Any]:
        return {"object": "list", "data": [{"id": model, "object": "model"} for model in models]}

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request) -> Response:
        payload = await request.json()
        if not isinstance(payload, Mapping):
            raise HTTPException(status_code=400, detail="Chat Completions body must be an object.")
        model = payload.get("model")
        if model not in models:
            raise HTTPException(status_code=400, detail="Requested model is not enabled on this forwarder.")
        started = time.perf_counter()
        try:
            async with httpx.AsyncClient(timeout=request_timeout_seconds) as client:
                upstream_response = await client.post(
                    f"{upstream}/chat/completions",
                    headers={"Authorization": f"Bearer {api_key}"},
                    json=dict(payload),
                )
        except httpx.HTTPError as exc:
            append_usage_event(
                model=str(model), status="network_error",
                elapsed_ms=(time.perf_counter() - started) * 1000, error=str(exc),
            )
            raise HTTPException(status_code=502, detail="Upstream gateway request failed.") from exc
        try:
            response_payload = upstream_response.json()
        except ValueError:
            response_payload = None
        append_usage_event(
            model=str(model), status=upstream_response.status_code,
            payload=response_payload if isinstance(response_payload, Mapping) else None,
            headers=upstream_response.headers,
            elapsed_ms=(time.perf_counter() - started) * 1000,
            error=upstream_response.text[:500] if upstream_response.status_code >= 400 else None,
        )
        if upstream_response.status_code >= 400:
            print(
                f"OpenAI forwarder upstream model={model} status={upstream_response.status_code} "
                f"body={upstream_response.text[:300].replace(chr(10), ' ')}",
                file=sys.stderr,
                flush=True,
            )
        content_type = upstream_response.headers.get("content-type", "application/json")
        return Response(
            content=upstream_response.content,
            status_code=upstream_response.status_code,
            media_type=content_type.split(";", 1)[0],
        )

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="Run a local OpenAI Chat Completions forwarder")
    parser.add_argument("--port", type=int, default=4029)
    parser.add_argument("--models", nargs="+", required=True)
    parser.add_argument("--request-timeout-seconds", type=float, default=600.0)
    args = parser.parse_args()
    api_base = os.getenv("BIRD_API_BASE", "").strip()
    api_key = os.getenv("BIRD_API_KEY", "").strip()
    if not api_base or not api_key:
        raise SystemExit("Set BIRD_API_BASE and BIRD_API_KEY before starting the forwarder.")
    uvicorn.run(
        create_app(
            upstream_base=api_base,
            api_key=api_key,
            allowed_models=args.models,
            request_timeout_seconds=args.request_timeout_seconds,
        ),
        host="127.0.0.1",
        port=args.port,
        log_level="warning",
    )


if __name__ == "__main__":
    main()
