#!/usr/bin/env python3
"""Run DeepAnalyze's official multi-round code protocol on one task payload."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from deepanalyze_agent import DeepAnalyzeGateway

MARKER = "__RESULT__"


def build_prompt(payload: dict) -> str:
    files = payload.get("files") or []
    data_lines = []
    for idx, item in enumerate(files, 1):
        data_lines.append(
            f'File {idx}:\n{{"name": "{item["path"]}", "size": "{item["size"]} bytes"}}'
        )
    return "\n".join(
        [
            "# Instruction",
            payload["prompt"],
            "",
            "# Data",
            "\n".join(data_lines) if data_lines else "(no files)",
            "",
            "# Response Protocol",
            "Use <Analyze>...</Analyze> for your reasoning and <Code>...</Code> for",
            "Python that runs in the current working directory; its stdout/stderr is",
            "returned to you between <Execute>...</Execute> tags. Iterate as needed.",
            "Keep <Analyze> under 150 words. Every reply MUST contain exactly one",
            "<Code> block or an <Answer> block; never reply with prose alone.",
            "Do not spend more than 3 rounds inspecting files; after that,",
            "compute the answer and write prediction.csv.",
            "Use short code cells (inspect, then compute, then write the file).",
            "Before finishing, the final answer MUST be saved by code as a UTF-8",
            "rectangular CSV named `prediction.csv` in the current working directory",
            "(header row first, ALL result rows). Then emit <Answer>...</Answer>.",
        ]
    )


def main() -> None:
    payload = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    result = {"usage": {}, "error": "", "infra": False}
    agent = None
    try:
        agent = DeepAnalyzeGateway(
            model_name=payload["model"],
            api_url=payload["base_url"].rstrip("/") + "/chat/completions",
            api_key=os.environ["DF_API_KEY"],
            max_rounds=int(payload.get("max_rounds") or 30),
            max_tokens=int(payload.get("max_tokens") or 8192),
        )
        out = agent.generate(build_prompt(payload), workspace=payload["workspace"])
        result["usage"] = out.get("usage") or {}
        result["rounds"] = out.get("rounds")
        result["answer_tail"] = str(out.get("answer") or "")[-500:]
    except Exception as exc:  # report; the harness classifies infra vs task
        result["error"] = f"{type(exc).__name__}: {exc}"[:800]
        if agent is not None:
            result["usage"] = dict(agent.usage)
        text = result["error"].lower()
        result["infra"] = any(
            token in text
            for token in (
                "http 400", "http 401", "http 403", "http 500", "http 502",
                "http 503", "http 504", "invalid token", "unauthorized",
                "rate limit", "timed out", "timeout", "connection",
                "overloaded", "服务可能有问题", "gateway request failed",
                "model_not_found", "no available channel",
            )
        )
    print(MARKER + json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
