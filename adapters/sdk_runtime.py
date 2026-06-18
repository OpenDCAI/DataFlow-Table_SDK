from __future__ import annotations

from pathlib import Path
from typing import Any


def describe_runtime_components() -> dict[str, Any]:
    """Return a static map of the SDK route pieces.

    This is intentionally import-light so docs and tests can run without
    instantiating the Claude Agent SDK client.
    """

    return {
        "entrypoint": "tableflows.processing.cli --execution-strategy sdk_processing",
        "legacy_bridge": "tableflows.processing.sdk_runtime.runtime.run_sdk_processing_workflow",
        "orchestrator": "tableflows.processing.sdk_runtime.orchestrator.run_processing_orchestrator",
        "config": "tableflows.processing.sdk_runtime.config.SDKProcessingConfig",
        "mcp_server": "tableflows.processing.sdk_runtime.tools.build_processing_mcp_server",
        "subagents": [
            "intent_profiler",
            "plan_decomposer",
            "csv_rule_binder",
            "csv_schema_projector",
            "csv_numeric_order_reviewer",
            "workbook_editor",
            "code_generator",
            "artifact_finalizer",
        ],
        "public_finalizers": [
            "tableflows.processing.sdk_runtime.csv_public_finalizer",
            "tableflows.processing.sdk_runtime.workbook_public_finalizer",
        ],
        "sandbox": "tableflows.processing.sdk_runtime.code_hygiene.run_stable_python_script",
        "offline_scoring": "legacy eval.py is called after final script execution by ProcessingRunner",
    }


def build_processing_tool_server(workspace_root: str | Path):
    from tableflows.processing.sdk_runtime.tools import build_processing_mcp_server

    return build_processing_mcp_server(workspace_root)


def build_processing_subagents(config):
    from tableflows.processing.sdk_runtime.subagents import build_subagents

    return build_subagents(config)
