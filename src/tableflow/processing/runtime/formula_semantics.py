"""Typed formula semantics and workbook dependency evidence.

This module does not attempt to reimplement Excel. It preserves the task's
model-proposed expression tree, extracts formula/reference facts with
openpyxl's tokenizer, binds them to evidence-backed targets, and reports when
recalculation is unavailable instead of pretending cached values are proof.
"""

from __future__ import annotations

import hashlib
from enum import Enum
from pathlib import Path
from typing import Any, Iterable, Iterator

from openpyxl import load_workbook
from openpyxl.formula.tokenizer import Tokenizer
from openpyxl.formula.translate import Translator
from openpyxl.utils.cell import get_column_letter, range_boundaries
from pydantic import BaseModel, Field, model_validator

from .evidence_policy import (
    EvidenceClaim,
    EvidencePhase,
    EvidenceSource,
    annotate_issue,
)
from .target_binding import BindingState, TargetReference


_MAX_EXPANDED_REFERENCE_CELLS = 100_000


class FormulaExpressionKind(str, Enum):
    LITERAL = "literal"
    REFERENCE = "reference"
    UNARY = "unary"
    BINARY = "binary"
    FUNCTION = "function"
    CONDITIONAL = "conditional"
    UNRESOLVED = "unresolved"


class FormulaExpression(BaseModel):
    kind: FormulaExpressionKind
    operator: str = ""
    value: Any = None
    reference: str = ""
    function: str = ""
    children: list["FormulaExpression"] = Field(default_factory=list)
    unresolved_reason: str = ""

    @model_validator(mode="after")
    def _validate_expression(self) -> "FormulaExpression":
        if self.kind is FormulaExpressionKind.REFERENCE and not self.reference.strip():
            raise ValueError("reference expression requires `reference`")
        if self.kind is FormulaExpressionKind.FUNCTION and not self.function.strip():
            raise ValueError("function expression requires `function`")
        if self.kind is FormulaExpressionKind.UNRESOLVED and not self.unresolved_reason.strip():
            raise ValueError("unresolved expression requires `unresolved_reason`")
        return self


class PeriodBinding(BaseModel):
    label: str = ""
    start: str = ""
    end: str = ""
    frequency: str = ""
    source_reference: str = ""
    public_quote: str = ""


class UnitBinding(BaseModel):
    label: str = ""
    scale: float = 1.0
    currency: str = ""
    source_reference: str = ""
    public_quote: str = ""

    @model_validator(mode="after")
    def _validate_scale(self) -> "UnitBinding":
        if self.scale <= 0:
            raise ValueError("unit scale must be positive")
        return self


class TaskFormulaRequirement(BaseModel):
    metric_id: str
    expression: FormulaExpression
    target_id: str
    public_quote: str
    source_bindings: dict[str, list[str]] = Field(default_factory=dict)
    period: PeriodBinding | None = None
    unit: UnitBinding | None = None
    unresolved: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_requirement(self) -> "TaskFormulaRequirement":
        if not self.metric_id.strip() or not self.target_id.strip():
            raise ValueError("formula requirement needs metric_id and target_id")
        return self


class TaskFormulaGraph(BaseModel):
    schema_version: str = "dataflow.processing.task_formula_graph.v1"
    requirements: list[TaskFormulaRequirement] = Field(default_factory=list)
    unresolved: list[str] = Field(default_factory=list)


class WorkbookFormulaCell(BaseModel):
    cell_id: str
    sheet: str
    coordinate: str
    formula: str
    normalized_formula: str = ""
    references: list[str] = Field(default_factory=list)
    unresolved_references: list[str] = Field(default_factory=list)


class WorkbookFormulaGraph(BaseModel):
    schema_version: str = "dataflow.processing.workbook_formula_graph.v1"
    workbook_path: str
    workbook_sha256: str
    formula_cells: list[WorkbookFormulaCell] = Field(default_factory=list)
    sheet_dimensions: dict[str, str] = Field(default_factory=dict)
    dependency_edges: list[tuple[str, str]] = Field(default_factory=list)
    circular_components: list[list[str]] = Field(default_factory=list)
    extraction_warnings: list[dict[str, Any]] = Field(default_factory=list)
    recalculation_status: str = "not_attempted"

    @property
    def by_cell_id(self) -> dict[str, WorkbookFormulaCell]:
        return {item.cell_id.casefold(): item for item in self.formula_cells}


class FormulaBinding(BaseModel):
    metric_id: str
    target: TargetReference
    exemplar_cells: list[str] = Field(default_factory=list)
    state: BindingState = BindingState.UNRESOLVED
    period: PeriodBinding | None = None
    unit: UnitBinding | None = None


class FormulaBindingGraph(BaseModel):
    schema_version: str = "dataflow.processing.formula_binding_graph.v1"
    bindings: list[FormulaBinding] = Field(default_factory=list)
    unresolved: list[str] = Field(default_factory=list)


class FormulaValidationReport(BaseModel):
    schema_version: str = "dataflow.processing.formula_validation.v1"
    valid: bool
    hard_issues: list[dict[str, Any]] = Field(default_factory=list)
    repair_issues: list[dict[str, Any]] = Field(default_factory=list)
    advisories: list[dict[str, Any]] = Field(default_factory=list)
    verified_formula_cells: list[str] = Field(default_factory=list)
    unknown_formula_cells: list[str] = Field(default_factory=list)
    recalculation_status: str = "not_attempted"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _cell_id(sheet: str, coordinate: str) -> str:
    escaped = sheet.replace("'", "''")
    return f"'{escaped}'!{coordinate}"


def _split_reference(reference: str, default_sheet: str) -> tuple[str, str] | None:
    text = str(reference or "").strip()
    if not text or "[" in text:
        return None
    if "!" in text:
        sheet, coordinate = text.rsplit("!", 1)
        sheet = sheet.strip("'").replace("''", "'")
    else:
        sheet, coordinate = default_sheet, text
    coordinate = coordinate.replace("$", "")
    try:
        range_boundaries(coordinate)
    except Exception:
        return None
    return sheet, coordinate


def _range_cells(sheet: str, coordinate_range: str) -> Iterator[str]:
    min_col, min_row, max_col, max_row = range_boundaries(coordinate_range)
    if None in {min_col, min_row, max_col, max_row}:
        raise ValueError("whole-row and whole-column references are not expanded")
    cell_count = (max_col - min_col + 1) * (max_row - min_row + 1)
    if cell_count > _MAX_EXPANDED_REFERENCE_CELLS:
        raise ValueError(
            f"reference expands to {cell_count} cells; limit is {_MAX_EXPANDED_REFERENCE_CELLS}"
        )
    for row in range(min_row, max_row + 1):
        for column in range(min_col, max_col + 1):
            yield _cell_id(sheet, f"{get_column_letter(column)}{row}")


def _formula_references(formula: str, sheet: str) -> tuple[list[str], list[str]]:
    references: list[str] = []
    unresolved: list[str] = []
    try:
        tokens = Tokenizer(formula).items
    except Exception as exc:
        return [], [f"tokenizer:{type(exc).__name__}:{exc}"]
    for token in tokens:
        if str(getattr(token, "subtype", "")).upper() != "RANGE":
            continue
        raw = str(getattr(token, "value", "") or "")
        parsed = _split_reference(raw, sheet)
        if parsed is None:
            unresolved.append(raw)
            continue
        ref_sheet, coordinate_range = parsed
        try:
            references.extend(_range_cells(ref_sheet, coordinate_range))
        except Exception:
            unresolved.append(raw)
    return list(dict.fromkeys(references)), list(dict.fromkeys(unresolved))


def _formula_operators_and_functions(formula: str) -> tuple[set[str], set[str]]:
    operators: set[str] = set()
    functions: set[str] = set()
    try:
        tokens = Tokenizer(formula).items
    except Exception:
        return operators, functions
    for token in tokens:
        token_type = str(getattr(token, "type", "")).upper()
        value = str(getattr(token, "value", "") or "").strip()
        if token_type.startswith("OPERATOR") and value:
            operators.add(value.casefold())
        if token_type == "FUNC" and str(getattr(token, "subtype", "")).upper() == "OPEN":
            functions.add(value.rstrip("(").casefold())
    return operators, functions


def _expression_requirements(
    expression: FormulaExpression,
) -> tuple[set[str], set[str], set[str]]:
    references: set[str] = set()
    operators: set[str] = set()
    functions: set[str] = set()
    stack = [expression]
    while stack:
        node = stack.pop()
        if node.kind is FormulaExpressionKind.REFERENCE and node.reference.strip():
            references.add(node.reference.strip())
        if node.operator.strip():
            operators.add(node.operator.strip().casefold())
        if node.function.strip():
            functions.add(node.function.strip().casefold())
        stack.extend(node.children)
    return references, operators, functions


def _requirement_reference_cells(
    requirement: TaskFormulaRequirement,
    *,
    default_sheet: str,
    target_cells: list[str] | None = None,
    target_cell_id: str = "",
) -> tuple[set[str], list[str]]:
    semantic_refs, _, _ = _expression_requirements(requirement.expression)
    cells: set[str] = set()
    unresolved: list[str] = []
    ordered_targets = list(target_cells or [])
    target_index = next(
        (
            index
            for index, item in enumerate(ordered_targets)
            if item.casefold() == target_cell_id.casefold()
        ),
        None,
    )
    for semantic_ref in semantic_refs:
        bindings = requirement.source_bindings.get(semantic_ref) or [semantic_ref]
        resolved_any = False
        for binding in bindings:
            parsed = _split_reference(binding, default_sheet)
            if parsed is None:
                continue
            sheet, coordinate_range = parsed
            bound_cells = list(_range_cells(sheet, coordinate_range))
            # A vector binding commonly declares one source period range for
            # one target period range. Each target formula should reference
            # the aligned source cell, not every period in that source range.
            if (
                target_index is not None
                and len(ordered_targets) > 1
                and len(bound_cells) == len(ordered_targets)
            ):
                cells.add(bound_cells[target_index])
            else:
                cells.update(bound_cells)
            resolved_any = True
        if not resolved_any:
            unresolved.append(semantic_ref)
    return cells, unresolved


def _normalized_formula(formula: str, coordinate: str) -> str:
    try:
        return Translator(formula, origin=coordinate).translate_formula("A1")
    except Exception:
        return formula


def _normalized_reference_token(reference: str, default_sheet: str) -> tuple[str, str] | None:
    parsed = _split_reference(reference, default_sheet)
    if parsed is None:
        return None
    sheet, coordinate_range = parsed
    min_col, min_row, max_col, max_row = range_boundaries(coordinate_range)
    normalized_sheet = sheet.casefold()
    if min_col == max_col and min_row == max_row:
        return "reference", f"{normalized_sheet}!{get_column_letter(min_col)}{min_row}"
    return (
        "range",
        f"{normalized_sheet}!{get_column_letter(min_col)}{min_row}:"
        f"{get_column_letter(max_col)}{max_row}",
    )


def _literal_token(value: Any) -> tuple[str, str]:
    if isinstance(value, bool):
        return "literal", str(value).casefold()
    if isinstance(value, (int, float)):
        return "literal", f"{float(value):.15g}"
    return "literal", str(value)


def _aligned_semantic_reference_token(
    requirement: TaskFormulaRequirement,
    semantic_reference: str,
    *,
    default_sheet: str,
    target_cells: list[str],
    target_cell_id: str,
) -> tuple[str, str] | None:
    bindings = requirement.source_bindings.get(semantic_reference) or [semantic_reference]
    if len(bindings) != 1:
        return None
    parsed = _split_reference(bindings[0], default_sheet)
    if parsed is None:
        return None
    sheet, coordinate_range = parsed
    bound_cells = list(_range_cells(sheet, coordinate_range))
    target_index = next(
        (
            index
            for index, item in enumerate(target_cells)
            if item.casefold() == target_cell_id.casefold()
        ),
        None,
    )
    if (
        target_index is not None
        and len(target_cells) > 1
        and len(bound_cells) == len(target_cells)
    ):
        cell = bound_cells[target_index]
        sheet_name, coordinate = cell.rsplit("!", 1)
        return "reference", f"{sheet_name.strip(chr(39)).casefold()}!{coordinate}"
    return _normalized_reference_token(bindings[0], default_sheet)


def _expected_simple_expression_signature(
    requirement: TaskFormulaRequirement,
    *,
    default_sheet: str,
    target_cells: list[str],
    target_cell_id: str,
) -> tuple[Any, ...] | None:
    expression = requirement.expression

    def leaf(node: FormulaExpression) -> tuple[str, str] | None:
        if node.kind is FormulaExpressionKind.REFERENCE:
            return _aligned_semantic_reference_token(
                requirement,
                node.reference,
                default_sheet=default_sheet,
                target_cells=target_cells,
                target_cell_id=target_cell_id,
            )
        if node.kind is FormulaExpressionKind.LITERAL:
            return _literal_token(node.value)
        return None

    direct = leaf(expression)
    if direct is not None:
        return ("leaf", direct)
    if expression.kind is not FormulaExpressionKind.BINARY or len(expression.children) != 2:
        return None
    left = leaf(expression.children[0])
    right = leaf(expression.children[1])
    operator = expression.operator.strip().casefold()
    if left is None or right is None or not operator:
        return None
    operands = (left, right)
    if operator in {"+", "*", "="}:
        operands = tuple(sorted(operands))
    return "binary", operator, *operands


def _candidate_simple_expression_signature(
    formula: str,
    *,
    default_sheet: str,
) -> tuple[Any, ...] | None:
    try:
        tokens = [
            token
            for token in Tokenizer(formula).items
            if str(getattr(token, "type", "")).upper() != "WSPACE"
        ]
    except Exception:
        return None

    def leaf(token: Any) -> tuple[str, str] | None:
        if str(getattr(token, "type", "")).upper() != "OPERAND":
            return None
        subtype = str(getattr(token, "subtype", "")).upper()
        value = str(getattr(token, "value", "") or "")
        if subtype == "RANGE":
            return _normalized_reference_token(value, default_sheet)
        if subtype == "NUMBER":
            try:
                return _literal_token(float(value))
            except ValueError:
                return None
        if subtype in {"TEXT", "LOGICAL"}:
            return "literal", value.strip('"').casefold() if subtype == "LOGICAL" else value.strip('"')
        return None

    if len(tokens) == 1:
        only = leaf(tokens[0])
        return ("leaf", only) if only is not None else None
    if len(tokens) != 3:
        return None
    left = leaf(tokens[0])
    right = leaf(tokens[2])
    operator_type = str(getattr(tokens[1], "type", "")).upper()
    operator = str(getattr(tokens[1], "value", "") or "").strip().casefold()
    if left is None or right is None or not operator_type.startswith("OPERATOR") or not operator:
        return None
    operands = (left, right)
    if operator in {"+", "*", "="}:
        operands = tuple(sorted(operands))
    return "binary", operator, *operands


def build_workbook_formula_graph(path: str | Path) -> WorkbookFormulaGraph:
    workbook_path = Path(path).resolve()
    keep_vba = workbook_path.suffix.casefold() in {".xlsm", ".xltm"}
    workbook = load_workbook(
        workbook_path,
        data_only=False,
        read_only=True,
        keep_links=False,
        keep_vba=keep_vba,
    )
    cells: list[WorkbookFormulaCell] = []
    sheet_dimensions: dict[str, str] = {}
    warnings: list[dict[str, Any]] = []
    try:
        for worksheet in workbook.worksheets:
            sheet_dimensions[worksheet.title] = worksheet.calculate_dimension()
            for row in worksheet.iter_rows():
                for cell in row:
                    value = cell.value
                    if not isinstance(value, str) or not value.startswith("="):
                        continue
                    references, unresolved = _formula_references(value, worksheet.title)
                    cells.append(
                        WorkbookFormulaCell(
                            cell_id=_cell_id(worksheet.title, cell.coordinate),
                            sheet=worksheet.title,
                            coordinate=cell.coordinate,
                            formula=value,
                            normalized_formula=_normalized_formula(value, cell.coordinate),
                            references=references,
                            unresolved_references=unresolved,
                        )
                    )
                    if unresolved:
                        warnings.append(
                            {
                                "code": "formula_reference_unresolved",
                                "cell": _cell_id(worksheet.title, cell.coordinate),
                                "references": unresolved,
                            }
                        )
    finally:
        workbook.close()

    formula_ids = {item.cell_id.casefold(): item.cell_id for item in cells}
    edges = [
        (item.cell_id, formula_ids[reference.casefold()])
        for item in cells
        for reference in item.references
        if reference.casefold() in formula_ids
    ]
    return WorkbookFormulaGraph(
        workbook_path=str(workbook_path),
        workbook_sha256=_sha256(workbook_path),
        formula_cells=cells,
        sheet_dimensions=sheet_dimensions,
        dependency_edges=edges,
        circular_components=_strongly_connected_formula_components(
            [item.cell_id for item in cells], edges
        ),
        extraction_warnings=warnings,
        recalculation_status="not_attempted_no_excel_engine",
    )


def _strongly_connected_formula_components(
    nodes: Iterable[str],
    edges: Iterable[tuple[str, str]],
) -> list[list[str]]:
    adjacency: dict[str, list[str]] = {node: [] for node in nodes}
    for source, target in edges:
        adjacency.setdefault(source, []).append(target)
    index = 0
    stack: list[str] = []
    on_stack: set[str] = set()
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    components: list[list[str]] = []

    def connect(node: str) -> None:
        nonlocal index
        indices[node] = index
        lowlink[node] = index
        index += 1
        stack.append(node)
        on_stack.add(node)
        for target in adjacency.get(node, []):
            if target not in indices:
                connect(target)
                lowlink[node] = min(lowlink[node], lowlink[target])
            elif target in on_stack:
                lowlink[node] = min(lowlink[node], indices[target])
        if lowlink[node] != indices[node]:
            return
        component: list[str] = []
        while stack:
            member = stack.pop()
            on_stack.remove(member)
            component.append(member)
            if member == node:
                break
        self_loop = node in adjacency.get(node, [])
        if len(component) > 1 or self_loop:
            components.append(sorted(component))

    for node in adjacency:
        if node not in indices:
            connect(node)
    return sorted(components, key=lambda item: tuple(item))


def build_formula_binding_graph(
    task_graph: TaskFormulaGraph,
    *,
    targets: Iterable[TargetReference],
    workbook_graph: WorkbookFormulaGraph,
) -> FormulaBindingGraph:
    by_target = {target.target_id: target for target in targets}
    formula_cells = workbook_graph.by_cell_id
    bindings: list[FormulaBinding] = []
    unresolved: list[str] = list(task_graph.unresolved)
    for requirement in task_graph.requirements:
        target = by_target.get(requirement.target_id)
        if target is None:
            unresolved.append(f"missing target: {requirement.target_id}")
            continue
        exemplars: list[str] = []
        for cell_id, cell in formula_cells.items():
            if target.sheet and cell.sheet.casefold() != target.sheet.casefold():
                continue
            exemplars.append(cell.cell_id)
        bindings.append(
            FormulaBinding(
                metric_id=requirement.metric_id,
                target=target,
                exemplar_cells=exemplars[:20],
                state=target.state,
                period=requirement.period,
                unit=requirement.unit,
            )
        )
    return FormulaBindingGraph(bindings=bindings, unresolved=list(dict.fromkeys(unresolved)))


def _target_cell_ids(target: TargetReference) -> list[str]:
    if not target.sheet or not target.range:
        return []
    parsed = _split_reference(target.range, target.sheet)
    if parsed is None:
        return []
    sheet, coordinate_range = parsed
    return list(_range_cells(sheet, coordinate_range))


def validate_formula_bindings(
    *,
    public_task: str,
    task_graph: TaskFormulaGraph,
    binding_graph: FormulaBindingGraph,
    candidate_graph: WorkbookFormulaGraph,
) -> FormulaValidationReport:
    hard: list[dict[str, Any]] = []
    repair: list[dict[str, Any]] = []
    advisories: list[dict[str, Any]] = list(candidate_graph.extraction_warnings)
    verified: list[str] = []
    unknown: list[str] = []
    requirements = {item.metric_id: item for item in task_graph.requirements}
    candidate_cells = candidate_graph.by_cell_id

    for binding in binding_graph.bindings:
        requirement = requirements.get(binding.metric_id)
        if requirement is None:
            continue
        quote_is_exact = bool(
            requirement.public_quote.strip()
            and requirement.public_quote.strip() in str(public_task or "")
        )
        if not quote_is_exact:
            repair.append(
                annotate_issue(
                    {
                        "code": "formula_requirement_quote_not_found",
                        "metric_id": binding.metric_id,
                        "message": "Formula requirement is not grounded by an exact public excerpt.",
                    },
                    EvidenceClaim(
                        code="formula_requirement_quote_not_found",
                        source=EvidenceSource.MODEL_GROUNDED_PROPOSAL,
                        phase=EvidencePhase.POST_EXECUTION,
                        failed=True,
                    ),
                )
            )
            continue
        for binding_kind, semantic_binding in (
            ("period", requirement.period),
            ("unit", requirement.unit),
        ):
            if semantic_binding is None or not semantic_binding.public_quote.strip():
                continue
            if semantic_binding.public_quote.strip() in str(public_task or ""):
                continue
            repair.append(
                annotate_issue(
                    {
                        "code": f"formula_{binding_kind}_quote_not_found",
                        "metric_id": binding.metric_id,
                        "message": (
                            f"The {binding_kind} binding is not grounded by its claimed exact "
                            "public-task excerpt."
                        ),
                    },
                    EvidenceClaim(
                        code=f"formula_{binding_kind}_quote_not_found",
                        source=EvidenceSource.MODEL_GROUNDED_PROPOSAL,
                        phase=EvidencePhase.POST_EXECUTION,
                        failed=True,
                    ),
                )
            )
        if requirement.unresolved:
            advisories.append(
                {
                    "code": "formula_requirement_unresolved",
                    "metric_id": binding.metric_id,
                    "items": list(requirement.unresolved),
                    "message": "The model explicitly preserved unresolved formula semantics.",
                }
            )
        target_cells = _target_cell_ids(binding.target)
        if not target_cells:
            advisories.append(
                {
                    "code": "formula_target_not_cell_addressable",
                    "metric_id": binding.metric_id,
                    "target_id": binding.target.target_id,
                }
            )
            continue
        for cell_id in target_cells:
            candidate = candidate_cells.get(cell_id.casefold())
            if candidate is None:
                issue = {
                    "code": "explicit_formula_target_not_written",
                    "metric_id": binding.metric_id,
                    "target_id": binding.target.target_id,
                    "cell": cell_id,
                    "message": "An explicitly bound formula target does not contain a formula.",
                }
                annotated = annotate_issue(
                    issue,
                    EvidenceClaim(
                        code=issue["code"],
                        source=EvidenceSource.ARTIFACT_DIFF,
                        phase=EvidencePhase.CANDIDATE_SELECTION,
                        failed=True,
                        directly_observed=True,
                        binds_explicit_constraint=binding.target.authorizes_write_scope,
                    ),
                )
                (hard if annotated["runtime_disposition"] == "hard_block" else repair).append(annotated)
                continue
            if "#REF!" in candidate.formula.upper():
                issue = {
                    "code": "formula_contains_broken_reference",
                    "metric_id": binding.metric_id,
                    "cell": cell_id,
                    "formula": candidate.formula,
                    "message": "Candidate formula contains #REF!.",
                }
                hard.append(
                    annotate_issue(
                        issue,
                        EvidenceClaim(
                            code=issue["code"],
                            source=EvidenceSource.ARTIFACT_DIFF,
                            phase=EvidencePhase.CANDIDATE_SELECTION,
                            failed=True,
                            directly_observed=True,
                            safety_impact=True,
                        ),
                    )
                )
                continue
            expected_refs, unresolved_refs = _requirement_reference_cells(
                requirement,
                default_sheet=binding.target.sheet,
                target_cells=target_cells,
                target_cell_id=cell_id,
            )
            actual_refs = {item.casefold() for item in candidate.references}
            missing_refs = sorted(
                reference for reference in expected_refs if reference.casefold() not in actual_refs
            )
            _, expected_operators, expected_functions = _expression_requirements(
                requirement.expression
            )
            actual_operators, actual_functions = _formula_operators_and_functions(
                candidate.formula
            )
            missing_operators = sorted(expected_operators - actual_operators)
            missing_functions = sorted(expected_functions - actual_functions)
            if unresolved_refs:
                repair.append(
                    annotate_issue(
                        {
                            "code": "formula_source_binding_unresolved",
                            "metric_id": binding.metric_id,
                            "cell": cell_id,
                            "semantic_references": unresolved_refs,
                            "message": "Formula expression references lack exact workbook source bindings.",
                        },
                        EvidenceClaim(
                            code="formula_source_binding_unresolved",
                            source=EvidenceSource.MODEL_GROUNDED_PROPOSAL,
                            phase=EvidencePhase.POST_EXECUTION,
                            failed=True,
                        ),
                    )
                )
            if missing_refs or missing_operators or missing_functions:
                repair.append(
                    annotate_issue(
                        {
                            "code": "formula_expression_not_lowered",
                            "metric_id": binding.metric_id,
                            "cell": cell_id,
                            "missing_references": missing_refs,
                            "missing_operators": missing_operators,
                            "missing_functions": missing_functions,
                            "observed_formula": candidate.formula,
                            "message": "Candidate formula does not lower all grounded expression relationships.",
                        },
                        EvidenceClaim(
                            code="formula_expression_not_lowered",
                            source=EvidenceSource.MODEL_GROUNDED_PROPOSAL,
                            phase=EvidencePhase.POST_EXECUTION,
                            failed=True,
                            directly_observed=True,
                        ),
                    )
                )
                continue
            expected_signature = _expected_simple_expression_signature(
                requirement,
                default_sheet=binding.target.sheet,
                target_cells=target_cells,
                target_cell_id=cell_id,
            )
            candidate_signature = _candidate_simple_expression_signature(
                candidate.formula,
                default_sheet=binding.target.sheet,
            )
            if expected_signature is None or candidate_signature is None:
                unknown.append(cell_id)
                advisories.append(
                    {
                        "code": "formula_semantic_equivalence_unknown",
                        "metric_id": binding.metric_id,
                        "cell": cell_id,
                        "observed_formula": candidate.formula,
                        "message": (
                            "Static validation confirmed required components but cannot prove the "
                            "ordered expression semantics for this formula."
                        ),
                    }
                )
                continue
            if expected_signature != candidate_signature:
                repair.append(
                    annotate_issue(
                        {
                            "code": "formula_expression_structure_mismatch",
                            "metric_id": binding.metric_id,
                            "cell": cell_id,
                            "expected_signature": list(expected_signature),
                            "observed_signature": list(candidate_signature),
                            "observed_formula": candidate.formula,
                            "message": (
                                "The candidate contains the expected components but their ordered "
                                "non-commutative relationship differs from the grounded proposal."
                            ),
                        },
                        EvidenceClaim(
                            code="formula_expression_structure_mismatch",
                            source=EvidenceSource.MODEL_GROUNDED_PROPOSAL,
                            phase=EvidencePhase.POST_EXECUTION,
                            failed=True,
                            directly_observed=True,
                        ),
                    )
                )
                continue
            verified.append(cell_id)

    if candidate_graph.circular_components:
        advisories.append(
            {
                "code": "formula_dependency_cycle_requires_engine_review",
                "components": candidate_graph.circular_components,
                "message": (
                    "Circular formulas may be intentional iterative calculations. They require an Excel-compatible "
                    "calculation engine or explicit task evidence; static extraction does not reject them."
                ),
            }
        )
    advisories.append(
        {
            "code": "formula_values_not_recalculated",
            "status": candidate_graph.recalculation_status,
            "message": "Formula structure was verified; calculated values remain unknown without an Excel-compatible engine.",
        }
    )
    return FormulaValidationReport(
        valid=not hard,
        hard_issues=hard,
        repair_issues=repair,
        advisories=advisories,
        verified_formula_cells=list(dict.fromkeys(verified)),
        unknown_formula_cells=list(dict.fromkeys(unknown)),
        recalculation_status=candidate_graph.recalculation_status,
    )
