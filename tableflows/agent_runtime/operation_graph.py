from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from tableflows.agent_runtime.agenda import EvidenceAgenda
from tableflows.agent_runtime.step_trace import StepRecord
from tableflows.contracts import OutputContract


class GraphModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class OperationNode(GraphModel):
    node_id: str
    node_type: str
    label: str = ""
    step_id: str = ""
    metadata: dict[str, Any] = Field(default_factory=dict)


class OperationEdge(GraphModel):
    source: str
    target: str
    edge_type: str = "data_dependency"


class OperationGraph(GraphModel):
    nodes: list[OperationNode] = Field(default_factory=list)
    edges: list[OperationEdge] = Field(default_factory=list)
    terminal_refs: list[str] = Field(default_factory=list)

    def node_ids(self) -> set[str]:
        return {node.node_id for node in self.nodes}


class GraphValidationReport(GraphModel):
    passed: bool
    blocking_reasons: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    covered_slots: list[str] = Field(default_factory=list)
    missing_slots: list[str] = Field(default_factory=list)


TRANSFORMATION_ACTIONS = {"try_join", "try_groupby", "try_sort", "try_filter", "apply_groupwise_mode_fill", "run_python_cell", "save_final_output"}


def _safe_node_id(ref: str) -> str:
    return "ref:" + ref.replace("\\", "/")


class OperationGraphBuilder:
    @staticmethod
    def build(records: list[StepRecord]) -> OperationGraph:
        graph = OperationGraph()
        known_nodes: set[str] = set()

        def add_node(node: OperationNode) -> None:
            if node.node_id not in known_nodes:
                graph.nodes.append(node)
                known_nodes.add(node.node_id)

        for record in records:
            if not record.success:
                continue
            for input_ref in record.input_refs:
                node_type = "input_table" if not input_ref.path.startswith("_agent_temp") else "intermediate_table"
                add_node(OperationNode(node_id=_safe_node_id(input_ref.ref), node_type=node_type, label=input_ref.path))
            if record.action not in TRANSFORMATION_ACTIONS:
                continue
            op_id = f"op:{record.step_id}"
            add_node(OperationNode(node_id=op_id, node_type="operation", label=record.action, step_id=record.step_id, metadata=record.model_dump(mode="json")))
            for input_ref in record.input_refs:
                graph.edges.append(OperationEdge(source=_safe_node_id(input_ref.ref), target=op_id))
            if record.output_ref:
                out_id = _safe_node_id(record.output_ref.ref)
                add_node(OperationNode(node_id=out_id, node_type="intermediate_table", label=record.output_ref.path, step_id=record.step_id))
                graph.edges.append(OperationEdge(source=op_id, target=out_id, edge_type="operation_output"))
                graph.terminal_refs.append(record.output_ref.ref)
        return graph


class OperationGraphValidator:
    FORBIDDEN = ("gold", "eval.py", "answer", "ground_truth", "hidden")

    @classmethod
    def validate(
        cls,
        graph: OperationGraph,
        records: list[StepRecord],
        *,
        agenda: EvidenceAgenda | None = None,
        output_contract: OutputContract | None = None,
    ) -> GraphValidationReport:
        reasons: list[str] = []
        warnings: list[str] = []
        node_ids = graph.node_ids()
        for edge in graph.edges:
            if edge.source not in node_ids or edge.target not in node_ids:
                reasons.append(f"dangling edge {edge.source}->{edge.target}")
        for node in graph.nodes:
            label = (node.label or "").lower()
            if any(token in label for token in cls.FORBIDDEN):
                reasons.append(f"forbidden artifact referenced: {node.label}")
        reasons.extend(cls._cycle_errors(graph))
        failed_used = [record.step_id for record in records if not record.success and record.action in TRANSFORMATION_ACTIONS]
        if failed_used:
            warnings.append(f"failed transformation steps ignored: {failed_used}")
        successful_transformations = [record for record in records if record.success and record.action in TRANSFORMATION_ACTIONS and record.output_ref]
        if not successful_transformations:
            reasons.append("no successful transformation output in graph")
        if graph.terminal_refs and not cls._terminal_reachable_from_inputs(graph):
            reasons.append("terminal output is not reachable from public input tables")
        covered = sorted({slot for record in records if record.success for slot in record.verified_slots})
        missing: list[str] = []
        if agenda is not None:
            required = [slot.slot_id for slot in agenda.required_slots()]
            missing = [slot_id for slot_id in required if slot_id not in covered and (agenda.get(slot_id) and agenda.get(slot_id).status.value == "verified") is False]
            if missing:
                reasons.append(f"required agenda slots not covered by step records: {missing}")
        if output_contract is not None and (output_contract.expected_columns or output_contract.exact_column_order):
            if not graph.terminal_refs:
                reasons.append("output contract exists but graph has no terminal table")
        return GraphValidationReport(
            passed=not reasons,
            blocking_reasons=reasons,
            warnings=warnings,
            covered_slots=covered,
            missing_slots=missing,
        )

    @staticmethod
    def _cycle_errors(graph: OperationGraph) -> list[str]:
        adjacency: dict[str, list[str]] = {}
        for edge in graph.edges:
            adjacency.setdefault(edge.source, []).append(edge.target)
        visiting: set[str] = set()
        visited: set[str] = set()

        def visit(node_id: str) -> bool:
            if node_id in visiting:
                return True
            if node_id in visited:
                return False
            visiting.add(node_id)
            for child in adjacency.get(node_id, []):
                if visit(child):
                    return True
            visiting.remove(node_id)
            visited.add(node_id)
            return False

        for node in graph.nodes:
            if visit(node.node_id):
                return ["operation graph contains a cycle"]
        return []

    @staticmethod
    def _terminal_reachable_from_inputs(graph: OperationGraph) -> bool:
        input_nodes = {node.node_id for node in graph.nodes if node.node_type == "input_table"}
        terminal_nodes = {_safe_node_id(ref) for ref in graph.terminal_refs}
        if not input_nodes or not terminal_nodes:
            return False
        adjacency: dict[str, list[str]] = {}
        for edge in graph.edges:
            adjacency.setdefault(edge.source, []).append(edge.target)
        frontier = list(input_nodes)
        seen = set(frontier)
        while frontier:
            node_id = frontier.pop()
            if node_id in terminal_nodes:
                return True
            for child in adjacency.get(node_id, []):
                if child not in seen:
                    seen.add(child)
                    frontier.append(child)
        return False
