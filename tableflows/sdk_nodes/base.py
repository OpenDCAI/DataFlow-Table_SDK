from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from tableflows.contracts import WorkflowState


@dataclass(frozen=True)
class NodeResult:
    state: WorkflowState
    summary: dict[str, Any] = field(default_factory=dict)


class ClaudeSDKNode:
    name = "claude_sdk_node_stub"
    system_prompt = ""
    allowed_tools: tuple[str, ...] = ()
    output_schema: Any = None

    def run(self, state: WorkflowState) -> NodeResult:
        raise NotImplementedError("Claude SDK node migration is out of scope for P0/P1.")

