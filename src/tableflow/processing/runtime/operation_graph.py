"""Model-grounded operation graph for complex processing tasks.

The graph is a structured proposal, not an oracle. Every node must cite the
literal public request or explicitly mark unresolved semantics. Validation is
structural and evidence-based; it never guesses an operation from keywords.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any, Iterable

from pydantic import BaseModel, Field, model_validator

from .evidence_policy import EvidenceSource
from .target_binding import (
    BindingState,
    TargetBindingIssue,
    TargetReference,
    resolve_target_binding,
)


class SourceReference(BaseModel):
    source_id: str
    entity: str = ""
    public_quote: str = ""
    evidence_source: EvidenceSource = EvidenceSource.MODEL_GROUNDED_PROPOSAL

    @model_validator(mode="after")
    def _validate_source(self) -> "SourceReference":
        if not self.source_id.strip():
            raise ValueError("source_id must be non-empty")
        return self


class OperationEffects(BaseModel):
    creates: list[str] = Field(default_factory=list)
    updates: list[str] = Field(default_factory=list)
    removes: list[str] = Field(default_factory=list)
    row_grain_after: str = ""
    ordering_after: str = ""
    preserves_outside_targets: bool = True


class OperationNode(BaseModel):
    node_id: str
    action: str
    description: str = ""
    public_quote: str = ""
    sources: list[SourceReference] = Field(default_factory=list)
    targets: list[TargetReference] = Field(default_factory=list)
    effects: OperationEffects = Field(default_factory=OperationEffects)
    depends_on: list[str] = Field(default_factory=list)
    unresolved: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_node(self) -> "OperationNode":
        if not self.node_id.strip():
            raise ValueError("node_id must be non-empty")
        if not self.action.strip():
            raise ValueError("action must be non-empty; use `custom` when no standard label fits")
        if self.node_id in self.depends_on:
            raise ValueError("operation node cannot depend on itself")
        return self


class OperationGraph(BaseModel):
    schema_version: str = "dataflow.processing.operation_graph.v1"
    objective_sha256: str = ""
    nodes: list[OperationNode] = Field(default_factory=list)
    unresolved: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_unique_nodes(self) -> "OperationGraph":
        node_ids = [node.node_id for node in self.nodes]
        if len(node_ids) != len(set(node_ids)):
            raise ValueError("operation graph node_id values must be unique")
        return self

    def as_legacy_operation_plan(self) -> list[dict[str, Any]]:
        """Compatibility view for existing public payload consumers."""

        return [
            {
                "step": index,
                "node_id": node.node_id,
                "operation": node.action,
                "public_evidence": node.public_quote,
                "inputs": [source.source_id for source in node.sources],
                "targets": [target.model_dump(mode="json") for target in node.targets],
                "depends_on": list(node.depends_on),
                "effects": node.effects.model_dump(mode="json"),
                "unresolved": list(node.unresolved),
                "why": node.description,
            }
            for index, node in enumerate(self.nodes, start=1)
        ]


class OperationGraphIssue(BaseModel):
    code: str
    message: str
    node_id: str = ""
    target_id: str = ""
    repairable: bool = True


class OperationGraphValidation(BaseModel):
    schema_version: str = "dataflow.processing.operation_graph_validation.v1"
    structurally_valid: bool
    grounded: bool
    graph: OperationGraph
    issues: list[OperationGraphIssue] = Field(default_factory=list)
    confirmed_target_ids: list[str] = Field(default_factory=list)
    candidate_target_ids: list[str] = Field(default_factory=list)

    @property
    def accepted_as_proposal(self) -> bool:
        return self.structurally_valid


@dataclass
class OperationGraphSession:
    """In-memory bridge between the MCP submission tool and final payload."""

    public_task: str
    workbook_entities: tuple[str, ...] = ()
    graph: OperationGraph | None = None
    validation: OperationGraphValidation | None = None
    submissions: list[dict[str, Any]] = field(default_factory=list)

    def observe_entities(self, entities: Iterable[str]) -> None:
        """Retain public entities discovered by inspection tools in this session."""

        merged: dict[str, str] = {
            str(item).strip().casefold(): str(item).strip()
            for item in self.workbook_entities
            if str(item).strip()
        }
        for item in entities:
            text = str(item).strip()
            if text:
                merged.setdefault(text.casefold(), text)
        self.workbook_entities = tuple(merged.values())

    def submit(self, raw_graph: dict[str, Any]) -> OperationGraphValidation:
        graph = OperationGraph.model_validate(raw_graph)
        validation = validate_operation_graph(
            graph,
            public_task=self.public_task,
            workbook_entities=self.workbook_entities,
        )
        self.graph = validation.graph
        self.validation = validation
        self.submissions.append(validation.model_dump(mode="json"))
        return validation


def _objective_digest(public_task: str) -> str:
    return hashlib.sha256(str(public_task or "").encode("utf-8")).hexdigest()


def _cycle_nodes(nodes: Iterable[OperationNode]) -> set[str]:
    graph = {node.node_id: tuple(node.depends_on) for node in nodes}
    visiting: set[str] = set()
    visited: set[str] = set()
    cycles: set[str] = set()

    def visit(node_id: str) -> None:
        if node_id in visiting:
            cycles.add(node_id)
            return
        if node_id in visited:
            return
        visiting.add(node_id)
        for dependency in graph.get(node_id, ()):
            if dependency in graph:
                visit(dependency)
                if dependency in cycles:
                    cycles.add(node_id)
        visiting.remove(node_id)
        visited.add(node_id)

    for node_id in graph:
        visit(node_id)
    return cycles


def validate_operation_graph(
    graph: OperationGraph,
    *,
    public_task: str,
    workbook_entities: Iterable[str] = (),
) -> OperationGraphValidation:
    issues: list[OperationGraphIssue] = []
    node_ids = {node.node_id for node in graph.nodes}
    normalized_nodes: list[OperationNode] = []
    confirmed_targets: list[str] = []
    candidate_targets: list[str] = []

    if graph.objective_sha256 and graph.objective_sha256 != _objective_digest(public_task):
        issues.append(
            OperationGraphIssue(
                code="operation_graph_objective_digest_mismatch",
                message="Operation graph was grounded against a different public objective.",
            )
        )

    for node in graph.nodes:
        normalized = node.model_copy(deep=True)
        quote = normalized.public_quote.strip()
        if quote and quote not in public_task:
            issues.append(
                OperationGraphIssue(
                    code="operation_node_quote_not_found",
                    node_id=node.node_id,
                    message="Node public_quote is not an exact excerpt of the public objective.",
                )
            )
        if not quote and not normalized.unresolved:
            issues.append(
                OperationGraphIssue(
                    code="operation_node_ungrounded",
                    node_id=node.node_id,
                    message="Node needs an exact public quote or an explicit unresolved item.",
                )
            )
        for dependency in normalized.depends_on:
            if dependency not in node_ids:
                issues.append(
                    OperationGraphIssue(
                        code="operation_dependency_missing",
                        node_id=node.node_id,
                        message=f"Unknown dependency: {dependency}",
                    )
                )

        resolved_targets: list[TargetReference] = []
        for target in normalized.targets:
            binding = resolve_target_binding(
                target,
                public_task=public_task,
                workbook_entities=workbook_entities,
            )
            resolved_targets.append(binding.target)
            for issue in binding.issues:
                issues.append(_target_issue(node.node_id, issue))
            if binding.authorizes_write_scope:
                confirmed_targets.append(binding.target.target_id)
            else:
                candidate_targets.append(binding.target.target_id)
        normalized.targets = resolved_targets
        normalized_nodes.append(normalized)

    cycles = _cycle_nodes(normalized_nodes)
    for node_id in sorted(cycles):
        issues.append(
            OperationGraphIssue(
                code="operation_dependency_cycle",
                node_id=node_id,
                message="Operation graph dependencies contain a cycle.",
            )
        )

    normalized_graph = graph.model_copy(
        update={
            "objective_sha256": _objective_digest(public_task),
            "nodes": normalized_nodes,
        },
        deep=True,
    )
    structural_codes = {"operation_dependency_missing", "operation_dependency_cycle"}
    structurally_valid = not any(issue.code in structural_codes for issue in issues)
    grounded = not any(
        issue.code
        in {
            "operation_graph_objective_digest_mismatch",
            "operation_node_quote_not_found",
            "operation_node_ungrounded",
            "explicit_target_quote_not_found",
            "explicit_target_quote_does_not_name_target",
            "confirmed_target_missing_from_schema",
        }
        for issue in issues
    )
    return OperationGraphValidation(
        structurally_valid=structurally_valid,
        grounded=grounded,
        graph=normalized_graph,
        issues=issues,
        confirmed_target_ids=list(dict.fromkeys(confirmed_targets)),
        candidate_target_ids=list(dict.fromkeys(candidate_targets)),
    )


def _target_issue(node_id: str, issue: TargetBindingIssue) -> OperationGraphIssue:
    return OperationGraphIssue(
        code=issue.code,
        node_id=node_id,
        target_id=issue.target_id,
        message=issue.message,
        repairable=issue.repairable,
    )
