"""Export the real model surface without starting Excel or a model request."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace

from tableflow.processing.config import ProcessingClaudeSDKConfig
from tableflow.processing.agents.swe_controller import (
    INSTANCE_TEMPLATE, NEXT_STEP_TEMPLATE, NO_OUTPUT_TEMPLATE,
    make_config,
)
from tableflow.processing.tools.function_calls import FORMAT_ERROR_TEMPLATE


def export(precise: bool = False, locator: bool = False, scripts: bool = False) -> dict:
    with tempfile.TemporaryDirectory(prefix="tableflow-prompts-") as directory:
        owner = SimpleNamespace(
            private=Path(directory), native_available=True,
            shell=SimpleNamespace(kind="powershell"), execution_timeout=600,
            hidden_native_methods={"open", "close"} | (set() if precise else {"read_facts", "observe"}),
        )
        config = ProcessingClaudeSDKConfig(
            swe_allow_paid=False, swe_precise_queries=precise, swe_label_locator=locator,
            swe_named_scripts=scripts, api_key="", base_url="http://127.0.0.1:1",
            model_name="prompt-export", swe_provider_protocol="openai_chat",
        )
        actual = make_config(owner, config)
        return {
            "capabilities": {"native_excel": True, "shell": "powershell", "precise_queries": precise,
                             "label_locator": locator, "named_scripts": scripts},
            "system": actual.templates.system_template,
            "instance_template": INSTANCE_TEMPLATE,
            "next_step_template": NEXT_STEP_TEMPLATE,
            "no_output_template": NO_OUTPUT_TEMPLATE,
            "format_error_template": FORMAT_ERROR_TEMPLATE,
            "tools": actual.tools.tools,
        }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--precise-queries", action="store_true")
    parser.add_argument("--label-locator", action="store_true")
    parser.add_argument("--named-scripts", action="store_true")
    parser.add_argument("--check", action="store_true", help="Compare with an existing export without writing")
    args = parser.parse_args(argv)
    value = export(args.precise_queries, args.label_locator, args.named_scripts)
    text = json.dumps(value, ensure_ascii=False, indent=2) + "\n"
    if args.check:
        return 0 if args.output.read_text(encoding="utf-8") == text else 1
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
