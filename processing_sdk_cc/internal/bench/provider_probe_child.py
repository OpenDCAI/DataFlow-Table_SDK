from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from processing_sdk_cc.internal.bench.run_online_lesson_ablation import probe_provider_ready
from processing_sdk_cc.internal.config import ProcessingClaudeSDKConfig


def _sanitize_probe(probe: dict[str, Any]) -> dict[str, Any]:
    sanitized = dict(probe)
    for key in ("api_key", "x-api-key", "authorization"):
        sanitized.pop(key, None)
    return sanitized


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Child process for bounded provider readiness probe.")
    parser.add_argument("--model", default="")
    parser.add_argument("--base-url", default="")
    parser.add_argument("--timeout-sec", type=int, default=30)
    return parser


def main() -> None:
    args = build_parser().parse_args()
    config = ProcessingClaudeSDKConfig()
    model = args.model or config.model_name
    base_url = args.base_url or config.base_url
    probe = probe_provider_ready(
        base_url=base_url,
        api_key=config.api_key,
        model=model,
        timeout_sec=max(1, int(args.timeout_sec)),
    )
    print(json.dumps(_sanitize_probe(probe), ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
