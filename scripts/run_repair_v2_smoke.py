"""Run the existing HDR-Bench runner through the local SDK proxy safely.

Gateway credentials are read inside this process and are never placed in
command-line arguments. Arguments not consumed by this launcher are forwarded
unchanged to ``tableflow.extraction.bench.run_hdrbench``.
"""

from __future__ import annotations

import argparse
import json
import os
import runpy
import sys
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--gateway-settings", required=True, type=Path)
    parser.add_argument("--proxy-port", type=int, default=18081)
    parser.add_argument(
        "--repair-mode",
        choices=["legacy", "evidence_v2"],
        default="evidence_v2",
    )
    args, runner_args = parser.parse_known_args()

    settings = json.loads(
        args.gateway_settings.read_text(encoding="utf-8")
    )
    api_base = str(settings.get("api_base") or "").strip()
    api_key = str(settings.get("api_key") or "").strip()
    target_model = str(
        settings.get("model") or "glm-4-flash"
    ).strip()
    if not api_base or not api_key:
        raise SystemExit(
            "Gateway settings must contain api_base and api_key."
        )

    proxy_url = f"http://127.0.0.1:{args.proxy_port}"
    os.environ.update(
        {
            "OPENAI_API_BASE": api_base,
            "OPENAI_API_KEY": api_key,
            "EVAL_API_BASE": api_base,
            "EVAL_API_KEY": api_key,
            "TABLEFLOW_PROXY_OPENAI_API_BASE": api_base,
            "TABLEFLOW_PROXY_OPENAI_API_KEY": api_key,
            "TABLEFLOW_PROXY_OPENAI_MODEL": target_model,
            "ANTHROPIC_BASE_URL": proxy_url,
            "ANTHROPIC_AUTH_TOKEN": "local-proxy-token",
            "TABLEFLOW_CLAUDE_AUTH_TOKEN": "local-proxy-token",
            "EXTRACTION_REPAIR_MODE": args.repair_mode,
        }
    )

    from tableflow.core.openai_anthropic_proxy import (
        ensure_local_proxy_running,
    )

    ensure_local_proxy_running()
    sys.argv = [
        "tableflow.extraction.bench.run_hdrbench",
        *runner_args,
    ]
    runpy.run_module(
        "tableflow.extraction.bench.run_hdrbench",
        run_name="__main__",
    )


if __name__ == "__main__":
    main()
