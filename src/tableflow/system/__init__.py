"""DataFlow unified system layer.

High-level natural-language entry that routes a task across extraction,
processing, analysis, and visualization stages. Each module remains
independently usable via its own Entry; this layer adds automatic routing,
typed inter-stage artifacts with boundary verification, and batch parallelism.

Module map (the paper's architecture, one responsibility each):
  registry      — stage capability specs (name, description, schema)
  prompts       — router system prompt: decomposition protocol + routing rules
  orchestrator  — the router agent loop; captures plan/routing audit trails
  stage_tools   — stage->MCP tool wrapping (timeout, circuit breaker, cache,
                  error taxonomy, agent-facing summaries)
  stages        — stage runners: module-boundary adapters (verbatim question
                  injection, knowledge passthrough, artifact publication)
  artifacts     — typed artifact registry (schema, provenance, verification)
  verification  — delivery verification reports for final outputs
  system        — DataFlowSystem public entry (run / run_async / run_batch)
"""

from __future__ import annotations

from .artifacts import Artifact, ArtifactVerification
from .registry import StageRegistry, StageSpec, default_registry
from .system import DataFlowSystem
from .verification import delivery_report

__all__ = [
    "Artifact",
    "ArtifactVerification",
    "DataFlowSystem",
    "StageRegistry",
    "StageSpec",
    "default_registry",
    "delivery_report",
]
