"""Stage registry — the extensibility core of the DataFlow system.

A StageSpec wraps one capability (extraction / processing / analysis, or any
future stage) behind a uniform interface. Registering a new stage makes it
available to the router agent without touching orchestrator code.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable


@dataclass
class StageSpec:
    """Declarative description of one pipeline stage.

    runner: an async callable taking (inputs: dict, context: dict) and returning
    a dict result. context is the run-scoped shared store letting a stage read
    upstream products (e.g. a CSV path produced by an earlier stage).
    """

    name: str
    description: str
    runner: Callable[[dict[str, Any], dict[str, Any]], Awaitable[dict[str, Any]]]
    input_schema: dict[str, Any] = field(default_factory=dict)
    produces: str = ""
    consumes: str | None = None


class StageRegistry:
    """Ordered collection of StageSpec, keyed by name."""

    def __init__(self) -> None:
        self._stages: dict[str, StageSpec] = {}

    def register(self, spec: StageSpec) -> None:
        if spec.name in self._stages:
            raise ValueError(f"stage already registered: {spec.name}")
        self._stages[spec.name] = spec

    def get(self, name: str) -> StageSpec:
        if name not in self._stages:
            raise KeyError(f"unknown stage: {name}")
        return self._stages[name]

    def all(self) -> list[StageSpec]:
        return list(self._stages.values())

    def names(self) -> list[str]:
        return list(self._stages.keys())

    def __contains__(self, name: str) -> bool:
        return name in self._stages

    def __len__(self) -> int:
        return len(self._stages)


def default_registry() -> StageRegistry:
    """Build the registry pre-loaded with the built-in stages."""
    from .stages import (
        ANALYSIS_STAGE,
        EXTRACTION_STAGE,
        PROCESSING_STAGE,
        VISUALIZATION_STAGE,
    )

    registry = StageRegistry()
    registry.register(EXTRACTION_STAGE)
    registry.register(PROCESSING_STAGE)
    registry.register(VISUALIZATION_STAGE)
    registry.register(ANALYSIS_STAGE)
    return registry
