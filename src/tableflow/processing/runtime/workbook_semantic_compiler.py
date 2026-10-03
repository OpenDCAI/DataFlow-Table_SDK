"""Compile public workbook evidence into a typed mutation contract.

The compiler is deliberately independent of benchmark evaluators and gold
workbooks.  Its only inputs are the public instruction, the public workbook,
and an optional public task contract/profile.  The resulting write set is
typed, evidence-carrying, and explicit about whether a range is binding or an
inference that still needs transactional validation.
"""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

from openpyxl import load_workbook
from openpyxl.cell.cell import MergedCell
from openpyxl.formula.tokenizer import Tokenizer
from openpyxl.formula.translate import Translator
from openpyxl.styles.numbers import is_date_format
from openpyxl.utils import column_index_from_string, get_column_letter, range_boundaries

from .workbook_streaming import StreamCell, StreamingWorkbook, is_large_workbook_package
from .intent_classification import (
    canonical_capability,
    extract_workbook_intent,
    grounded_model_capabilities,
    public_directive_text,
)

_MAX_TARGET_CELLS = 4_000
_MAX_FORMULA_NODES = 50_000
_MAX_DEPENDENCIES_PER_FORMULA = 64
_MAX_FORMULA_GRAPH_EDGES = 200_000
_MAX_FORMULA_PROPOSALS = 512
_MAX_PERIOD_REFERENCE_DEPTH = 32
_FORMULA_ERROR_PREFIXES = ("#REF!", "#DIV/0!", "#VALUE!", "#NAME?", "#N/A")
_TRUE_VALUES = frozenset({"1", "true", "yes", "on", "enabled"})
_TASK_RANGE_PATTERN = re.compile(
    r"(?:(?P<sheet>'[^']+'|[A-Za-z0-9_ .,&\-\u0600-\u06ff]+)!)?"
    r"(?P<start>\$?[A-Z]{1,3}\$?[1-9][0-9]*)"
    r"(?:\s*:\s*(?P<end>\$?[A-Z]{1,3}\$?[1-9][0-9]*))?",
    re.IGNORECASE,
)
_CONTEXTUAL_RANGE_PATTERN = re.compile(
    r"\b(?:target\s+(?:range|cell)|(?:placed|put|write|written|enter|entered|"
    r"fill|filled)\s+(?:into|in|at|to)?\s*(?:the\s+)?(?:target\s+)?"
    r"(?:cell|range)?)\s*:?\s*(?P<range>"
    r"(?:(?:'[^']+'|[A-Za-z0-9_ .,&\-\u0600-\u06ff]+)!)?"
    r"\$?[A-Z]{1,3}\$?[1-9][0-9]*(?::\$?[A-Z]{1,3}\$?[1-9][0-9]*)?)",
    re.IGNORECASE,
)
_EXPLICIT_TARGET_RANGE_PATTERN = re.compile(
    r"\btarget\s+(?:range|cell)\s*:?\s*(?P<range>"
    r"(?:(?:'[^']+'|[A-Za-z0-9_ .,&\-\u0600-\u06ff]+)!)?"
    r"\$?[A-Z]{1,3}\$?[1-9][0-9]*(?::\$?[A-Z]{1,3}\$?[1-9][0-9]*)?)",
    re.IGNORECASE,
)
_TARGET_SHEET_PATTERN = re.compile(
    r"target\s+sheet\s*:\s*(?P<sheet>'[^']+'|[A-Za-z0-9_ .,&\-\u0600-\u06ff]+?)"
    r"(?:\.|\n|$)",
    re.IGNORECASE,
)
_LINK_PATTERN = re.compile(
    r"\bin\s+(?:the\s+)?(?P<target>[^,.;\n]+?)\s+(?:work)?sheet\s*,\s*"
    r"link\s+(?P<labels>[^.;\n]+?)\s+from\s+(?:the\s+)?"
    r"(?P<source>[^,.;\n]+?)\s+(?:work)?sheet\b",
    re.IGNORECASE,
)
_YEAR_PATTERN = re.compile(
    r"(?<!\d)(?:(?:fy)\s*)?(?P<year>20\d{2}|\d{2})(?P<status>[aep])?(?!\d)",
    re.IGNORECASE,
)
_QUARTER_PATTERN = re.compile(
    r"(?:(?P<quarter>q[1-4])\s*[- /]?\s*(?P<year>20\d{2}|\d{2})|"
    r"(?P<year_first>20\d{2}|\d{2})\s*[- /]?\s*(?P<quarter_last>q[1-4]))",
    re.IGNORECASE,
)
_PERIOD_REFERENCE_PATTERN = re.compile(
    r"^=\+?(?:(?:'(?P<quoted_sheet>(?:[^']|'')+)'|"
    r"(?P<plain_sheet>[A-Za-z0-9_ .,&\-]+))!)?"
    r"\$?(?P<column>[A-Z]{1,3})\$?(?P<row>[1-9][0-9]*)"
    r"(?:\s*(?P<operator>[+-])\s*(?P<offset>\d+))?$",
    re.IGNORECASE,
)
_PERIOD_MONTH_SHIFT_PATTERN = re.compile(
    r"^=\+?(?P<function>EOMONTH|EDATE)\(\s*(?P<reference>.+?)\s*,\s*"
    r"(?P<months>-?\d+)\s*\)$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class PeriodBinding:
    axis: str
    index: int
    header_cell: str
    raw_value: str
    normalized_period: str
    kind: str
    confidence: str


@dataclass(frozen=True)
class TypedWriteRegion:
    sheet: str
    a1_range: str
    role: str
    value_kind: str
    unit: str
    allowed_facets: tuple[str, ...]
    evidence: tuple[str, ...]
    confidence: str
    binding: bool
    label_cell: str = ""
    label: str = ""
    period_axis: tuple[PeriodBinding, ...] = ()


@dataclass(frozen=True)
class FormulaProposal:
    sheet: str
    cell: str
    formula: str
    rule: str
    confidence: str
    evidence: tuple[str, ...]
    source_cells: tuple[str, ...]
    dependencies: tuple[str, ...]
    style_id: int


@dataclass(frozen=True)
class WorkbookSemanticContract:
    schema_version: str
    public_input: str
    instruction_sha256: str
    operation_family: str
    write_set: tuple[TypedWriteRegion, ...]
    source_parameters: tuple[TypedWriteRegion, ...]
    formula_proposals: tuple[FormulaProposal, ...]
    formula_dependency_graph: dict[str, Any]
    preservation_contract: dict[str, Any]
    formatting_contract: dict[str, Any]
    output_layout_contract: dict[str, Any]
    operation_capabilities: tuple[str, ...] = ()
    operation_capability_evidence: tuple[dict[str, Any], ...] = ()
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def prompt_summary(self) -> dict[str, Any]:
        """Return the bounded portion useful to the code-generating agent."""

        return {
            "schema_version": self.schema_version,
            "source": "public_workbook_and_instruction_only",
            "operation_family": self.operation_family,
            "operation_capabilities": list(self.operation_capabilities),
            "operation_capability_evidence": [
                dict(item) for item in self.operation_capability_evidence[:24]
            ],
            "typed_write_set": [asdict(item) for item in self.write_set[:24]],
            "source_parameters": [asdict(item) for item in self.source_parameters[:16]],
            "formula_proposals": [asdict(item) for item in self.formula_proposals[:32]],
            "formula_graph_summary": {
                key: self.formula_dependency_graph.get(key)
                for key in ("node_count", "edge_count", "acyclic", "cycle_count", "parse_error_count")
            },
            "formatting_contract": self.formatting_contract,
            "output_layout_contract": self.output_layout_contract,
            "preservation_contract": self.preservation_contract,
            "warnings": list(self.warnings),
        }

    def authorized_ranges(self) -> list[tuple[str, str]]:
        """Ranges safe enough for the mutation validator to treat as writable."""

        return [
            (item.sheet, item.a1_range)
            for item in self.write_set
            if item.binding or item.confidence == "high"
        ]

    def supports(self, capability: str) -> bool:
        return capability == self.operation_family or capability in self.operation_capabilities


def workbook_semantic_engine_enabled() -> bool:
    import os

    # Retained for offline comparison and migration only. The evidence-first
    # runtime uses the model-grounded operation/formula graphs and observed
    # workbook diffs; heuristic compilation must be explicitly opted into.
    return os.getenv("DF_PROCESSING_SDK_WORKBOOK_SEMANTIC_ENGINE_V1", "0").strip().casefold() in _TRUE_VALUES


def reconcile_workbook_operation_intent(
    contract: WorkbookSemanticContract,
    *,
    instruction: str,
    model_task_contract: dict[str, Any] | None = None,
    model_operation_plan: list[dict[str, Any]] | None = None,
) -> tuple[WorkbookSemanticContract, dict[str, Any]]:
    """Resolve novel wording from the existing model response without a new call.

    Deterministic intent evidence remains authoritative.  A model-only
    capability is added only when the model cites a non-trivial exact excerpt
    from the public instruction.  The returned capability is still merely an
    authorization candidate: transaction validation must observe a matching,
    bounded workbook diff before the artifact can be accepted.
    """

    report = grounded_model_capabilities(
        instruction=instruction,
        task_contract=model_task_contract,
        operation_plan=model_operation_plan,
    )
    accepted = [
        str(item)
        for item in report.get("accepted_capabilities") or []
        if canonical_capability(item)
    ]
    capabilities = list(contract.operation_capabilities)
    for capability in accepted:
        if capability not in capabilities:
            capabilities.append(capability)
    primary = contract.operation_family
    if primary == "general_mutation":
        concrete = [item for item in accepted if item != "general_mutation"]
        if concrete:
            primary = concrete[0]
            capabilities = [primary, *(item for item in capabilities if item != primary)]

    evidence = [dict(item) for item in contract.operation_capability_evidence]
    for item in report.get("accepted_evidence") or []:
        if not isinstance(item, dict):
            continue
        evidence.append(
            {
                "capability": str(item.get("capability") or ""),
                "status": "requested",
                "confidence": "model_grounded",
                "source": str(item.get("source") or "model"),
                "clause": str(item.get("public_evidence") or ""),
            }
        )
    preservation = dict(contract.preservation_contract)
    preservation["structural_changes_allowed"] = any(
        item in {"visualization", "new_sheet"} for item in capabilities
    )
    report["deterministic_capabilities"] = list(contract.operation_capabilities)
    report["reconciled_capabilities"] = capabilities
    report["primary_operation_family"] = primary
    report["transaction_confirmation_required"] = True
    return (
        replace(
            contract,
            operation_family=primary,
            operation_capabilities=tuple(capabilities),
            operation_capability_evidence=tuple(evidence),
            preservation_contract=preservation,
        ),
        report,
    )


def _declared_workbook_capabilities(
    workbook_task_contract: dict[str, Any],
) -> tuple[str, ...]:
    containers = [workbook_task_contract]
    nested = workbook_task_contract.get("task_contract")
    if isinstance(nested, dict):
        containers.append(nested)
    result: list[str] = []
    for container in containers:
        for key in ("mutation_capabilities", "operation_capabilities"):
            values = container.get(key) or []
            if isinstance(values, str):
                values = [values]
            for value in values:
                capability = canonical_capability(value)
                if capability and capability not in result:
                    result.append(capability)
        capability = canonical_capability(container.get("operation_family"))
        if capability and capability not in result:
            result.append(capability)
    return tuple(result)


def compile_workbook_semantics(
    *,
    public_input: Path,
    instruction: str,
    public_profile: dict[str, Any] | None = None,
    workbook_task_contract: dict[str, Any] | None = None,
) -> WorkbookSemanticContract:
    """Compile a public-only semantic contract for one workbook."""

    path = Path(public_input)
    keep_vba = path.suffix.lower() in {".xlsm", ".xltm"}
    # Profiling opens its own workbook.  Complete that bounded pass before the
    # formula workbook is opened so large styled templates are not resident in
    # memory twice.
    profile = public_profile or _profile_for_compiler(path, instruction)
    if is_large_workbook_package(path):
        return _compile_streaming_workbook_semantics(
            path=path,
            instruction=instruction,
            profile=profile,
            workbook_task_contract=workbook_task_contract or {},
        )
    workbook = load_workbook(path, data_only=False, keep_vba=keep_vba, keep_links=True)
    try:
        operation_intent = extract_workbook_intent(
            instruction,
            declared_capabilities=_declared_workbook_capabilities(
                workbook_task_contract or {}
            ),
        )
        operation_family = str(operation_intent["primary"])
        operation_capabilities = tuple(operation_intent["capabilities"])
        region_family = (
            "formula_completion"
            if {"formula_completion", "debugging"}.intersection(operation_capabilities)
            else "formatting"
            if "formatting" in operation_capabilities
            else operation_family
        )
        explicit_ranges = resolve_public_target_ranges(
            instruction=instruction,
            workbook_task_contract=workbook_task_contract or {},
            sheet_names=workbook.sheetnames,
        )
        write_set, sources = _compile_write_set(
            workbook=workbook,
            profile=profile,
            instruction=instruction,
            operation_family=operation_family,
            operation_capabilities=operation_capabilities,
            explicit_ranges=explicit_ranges,
            allow_inferred_targets=operation_intent.get("status") == "resolved",
        )
        derived_regions, derived_layout, derived_proposals = _compile_named_derived_column_contract(
            workbook=workbook,
            instruction=instruction,
            operation_family=operation_family,
            operation_capabilities=operation_capabilities,
        )
        write_set.extend(derived_regions)
        categorical_formatting_regions = _compile_categorical_row_formatting_regions(
            workbook=workbook,
            instruction=instruction,
            operation_family=operation_family,
            operation_capabilities=operation_capabilities,
        )
        write_set.extend(categorical_formatting_regions)
        formatting_region = None
        if not categorical_formatting_regions:
            formatting_region = _compile_named_formatting_region(
                workbook=workbook,
                instruction=instruction,
                operation_family=operation_family,
                operation_capabilities=operation_capabilities,
            )
            if formatting_region is not None:
                write_set.append(formatting_region)
        write_set = _dedupe_write_regions(workbook, write_set)
        if "debugging" in operation_capabilities:
            write_set.extend(_audit_formula_outlier_regions(workbook, write_set))
            write_set = _dedupe_write_regions(workbook, write_set)
        graph = _compile_formula_dependency_graph(workbook)
        proposals = _compile_formula_proposals(
            workbook=workbook,
            instruction=instruction,
            operation_family=operation_family,
            operation_capabilities=operation_capabilities,
            write_set=write_set,
        )
        proposals = _dedupe_formula_proposals([*proposals, *derived_proposals])
        formatting_contract = _compile_formatting_contract(
            instruction,
            operation_capabilities=operation_capabilities,
        )
        if formatting_region is not None and formatting_contract:
            formatting_contract.update(
                {
                    "target_sheet": formatting_region.sheet,
                    "target_range": formatting_region.a1_range,
                    "target_header": formatting_region.label,
                    "portable_rule_guidance": (
                        "Prefer an explicit formula/expression conditional-format rule when the public "
                        "condition can be represented relative to the first target cell; semantically "
                        "equivalent built-in Excel rules remain valid."
                    ),
                }
            )
        output_layout_contract = derived_layout or _compile_output_layout_contract(
            workbook=workbook,
            instruction=instruction,
            operation_family=operation_family,
            operation_capabilities=operation_capabilities,
        )
        if output_layout_contract.get("mode") == "existing_table_row_reorder":
            sheet_name = str(output_layout_contract.get("source_sheet") or "")
            table_range = str(output_layout_contract.get("table_range") or "")
            if sheet_name in workbook.sheetnames and table_range and not any(
                item.sheet == sheet_name and item.a1_range == table_range
                for item in write_set
            ):
                write_set.append(
                    _typed_region(
                        workbook[sheet_name],
                        a1_range=table_range,
                        operation_family=operation_family,
                        evidence=(
                            "public_sort_or_row_order_instruction",
                            "public_input_table_range",
                        ),
                        confidence="high",
                        binding=True,
                    )
                )
        for proposal in proposals:
            if proposal.rule != "explicit_cross_sheet_link" or any(
                item.sheet == proposal.sheet and _coordinate_in_range(proposal.cell, item.a1_range)
                for item in write_set
            ):
                continue
            write_set.append(
                _typed_region(
                    workbook[proposal.sheet],
                    a1_range=proposal.cell,
                    operation_family=operation_family,
                    evidence=proposal.evidence + ("explicit_public_cross_sheet_link_target",),
                    confidence="high",
                    binding=True,
                )
            )
        warnings: list[str] = []
        if operation_intent.get("status") == "ambiguous":
            warnings.append("public_operation_intent_requires_model_grounding")
        if not write_set and not any(
            capability in {"visualization", "new_sheet"}
            for capability in operation_capabilities
        ):
            warnings.append("public_write_set_unresolved")
        if graph.get("cycle_count"):
            warnings.append("public_formula_dependency_cycle_detected")
        if graph.get("scan_truncated"):
            warnings.append("public_formula_graph_scan_truncated")
        return WorkbookSemanticContract(
            schema_version="dataflow.sdk_workbook_semantic_contract.v1",
            public_input=str(path),
            instruction_sha256=hashlib.sha256(str(instruction or "").encode("utf-8")).hexdigest(),
            operation_family=operation_family,
            write_set=tuple(write_set),
            source_parameters=tuple(sources),
            formula_proposals=tuple(proposals),
            formula_dependency_graph=graph,
            preservation_contract={
                "policy": "minimum_public_write_set",
                "protected_outside_write_set": [
                    "cell_values",
                    "cell_formulas",
                    "cell_styles",
                    "merged_ranges",
                    "tables",
                    "defined_names",
                    "row_dimensions",
                    "column_dimensions",
                    "sheet_order",
                    "drawings_and_charts",
                ],
                "protected_text_labels": True,
                "structural_changes_allowed": any(
                    capability in {"visualization", "new_sheet"}
                    for capability in operation_capabilities
                ),
                "candidate_ranges_are_binding": False,
                "high_confidence_ranges_are_transaction_authorized": True,
            },
            formatting_contract=formatting_contract,
            output_layout_contract=output_layout_contract,
            operation_capabilities=operation_capabilities,
            operation_capability_evidence=tuple(operation_intent["evidence"]),
            warnings=tuple(warnings),
        )
    finally:
        workbook.close()


def _compile_streaming_workbook_semantics(
    *,
    path: Path,
    instruction: str,
    profile: dict[str, Any],
    workbook_task_contract: dict[str, Any],
) -> WorkbookSemanticContract:
    """Compile a bounded contract without materializing styled blank cells."""

    with StreamingWorkbook(path) as workbook:
        operation_intent = extract_workbook_intent(
            instruction,
            declared_capabilities=_declared_workbook_capabilities(
                workbook_task_contract
            ),
        )
        operation_family = str(operation_intent["primary"])
        operation_capabilities = tuple(operation_intent["capabilities"])
        region_family = (
            "formula_completion"
            if {"formula_completion", "debugging"}.intersection(operation_capabilities)
            else "formatting"
            if "formatting" in operation_capabilities
            else operation_family
        )
        explicit_ranges = resolve_public_target_ranges(
            instruction=instruction,
            workbook_task_contract=workbook_task_contract,
            sheet_names=workbook.sheet_names,
        )
        for sheet_profile in profile.get("sheets") or []:
            if not isinstance(sheet_profile, dict):
                continue
            sheet = str(sheet_profile.get("sheet") or "")
            for candidate in sheet_profile.get("candidate_target_regions") or []:
                if not isinstance(candidate, dict) or "task_text_range" not in (candidate.get("evidence") or []):
                    continue
                if operation_intent.get("status") != "resolved":
                    continue
                item = (sheet, str(candidate.get("range") or "").replace("$", "").upper())
                if sheet in workbook.sheet_names and item[1] and item not in explicit_ranges:
                    explicit_ranges.append(item)
        write_set = [
            TypedWriteRegion(
                sheet=sheet,
                a1_range=a1_range,
                role="output",
                value_kind=_value_kind(region_family),
                unit=_infer_unit_from_instruction(instruction),
                allowed_facets=_allowed_facets(region_family, _value_kind(region_family)),
                evidence=("explicit_public_target_range", "streaming_large_workbook_binding"),
                confidence="high",
                binding=True,
            )
            for sheet, a1_range in explicit_ranges
        ]
        source_parameters: list[TypedWriteRegion] = []
        existing_regions = {(item.sheet, item.a1_range, item.role) for item in write_set}
        for sheet_profile in profile.get("sheets") or []:
            if not isinstance(sheet_profile, dict):
                continue
            sheet = str(sheet_profile.get("sheet") or "")
            if sheet not in workbook.sheet_names:
                continue
            for anchor in sheet_profile.get("task_label_anchors") or []:
                if not isinstance(anchor, dict):
                    continue
                label_cell = str(anchor.get("cell") or "").replace("$", "").upper()
                label = str(anchor.get("label") or "")
                evidence = tuple(str(item) for item in anchor.get("evidence") or [])
                if "public_task_source_parameter" in evidence and label_cell:
                    source_parameters.append(
                        TypedWriteRegion(
                            sheet=sheet,
                            a1_range=label_cell,
                            role="source_parameter",
                            value_kind="unknown",
                            unit=_infer_unit_from_instruction(label),
                            allowed_facets=(),
                            evidence=evidence,
                            confidence="high",
                            binding=False,
                            label_cell=label_cell,
                            label=label,
                        )
                    )
                    continue
                if operation_intent.get("status") != "resolved":
                    continue
                # Profile-derived label bands are useful planning hypotheses,
                # but only explicit ranges or independently proven formula
                # gaps may authorize a mutation.
                confidence = "medium"
                for a1_range in anchor.get("candidate_write_ranges") or []:
                    normalized_range = str(a1_range).replace("$", "").upper()
                    key = (sheet, normalized_range, "output")
                    if not normalized_range or key in existing_regions:
                        continue
                    value_kind = _value_kind(region_family)
                    write_set.append(
                        TypedWriteRegion(
                            sheet=sheet,
                            a1_range=normalized_range,
                            role="output",
                            value_kind=value_kind,
                            unit=_infer_unit_from_instruction(f"{label} {instruction}"),
                            allowed_facets=_allowed_facets(region_family, value_kind),
                            evidence=evidence + (
                                "public_task_named_label",
                                "streaming_style_band",
                            ),
                            confidence=confidence,
                            binding=False,
                            label_cell=label_cell,
                            label=label,
                        )
                    )
                    existing_regions.add(key)
        derived_regions, derived_layout, derived_proposals = _compile_streaming_named_derived_column_contract(
            workbook=workbook,
            instruction=instruction,
            operation_family=operation_family,
            operation_capabilities=operation_capabilities,
        )
        write_set.extend(derived_regions)
        categorical_formatting_regions = _compile_streaming_categorical_row_formatting_regions(
            workbook=workbook,
            instruction=instruction,
            operation_family=operation_family,
            operation_capabilities=operation_capabilities,
        )
        write_set.extend(categorical_formatting_regions)
        formatting_region = None
        if not categorical_formatting_regions:
            formatting_region = _compile_streaming_named_formatting_region(
                workbook=workbook,
                instruction=instruction,
                operation_family=operation_family,
                operation_capabilities=operation_capabilities,
            )
            if formatting_region is not None:
                write_set.append(formatting_region)
        write_set = list(
            {
                (item.sheet, item.a1_range, item.role): item
                for item in write_set
            }.values()
        )
        graph = _compile_formula_dependency_graph_streaming(workbook)
        formatting_contract = _compile_formatting_contract(
            instruction,
            operation_capabilities=operation_capabilities,
        )
        if formatting_region is not None and formatting_contract:
            formatting_contract.update(
                {
                    "target_sheet": formatting_region.sheet,
                    "target_range": formatting_region.a1_range,
                    "target_header": formatting_region.label,
                    "portable_rule_guidance": (
                        "Prefer an explicit formula/expression conditional-format rule when the public "
                        "condition can be represented relative to the first target cell; semantically "
                        "equivalent built-in Excel rules remain valid."
                    ),
                }
            )
        output_layout_contract = derived_layout or _compile_streaming_output_layout_contract(
            workbook=workbook,
            instruction=instruction,
            operation_family=operation_family,
            operation_capabilities=operation_capabilities,
        )
        if output_layout_contract.get("mode") == "existing_table_row_reorder":
            sheet_name = str(output_layout_contract.get("source_sheet") or "")
            table_range = str(output_layout_contract.get("table_range") or "")
            if sheet_name and table_range and not any(
                item.sheet == sheet_name and item.a1_range == table_range
                for item in write_set
            ):
                write_set.append(
                    TypedWriteRegion(
                        sheet=sheet_name,
                        a1_range=table_range,
                        role="output",
                        value_kind="mixed",
                        unit="unknown",
                        allowed_facets=_allowed_facets(operation_family, "mixed"),
                        evidence=(
                            "public_sort_or_row_order_instruction",
                            "public_input_table_range",
                            "streaming_large_workbook_binding",
                        ),
                        confidence="high",
                        binding=True,
                    )
                )
        proposals = _streaming_formula_proposals(
            workbook=workbook,
            operation_family=operation_family,
            operation_capabilities=operation_capabilities,
            write_set=write_set,
        )
        proposals = _dedupe_formula_proposals([*proposals, *derived_proposals])
        if "debugging" in operation_capabilities:
            audit_proposals = _streaming_audit_formula_proposals(workbook)
            proposals = _dedupe_formula_proposals([*proposals, *audit_proposals])
            existing_regions = {(item.sheet, item.a1_range) for item in write_set}
            for proposal in audit_proposals:
                key = (proposal.sheet, proposal.cell)
                if key in existing_regions:
                    continue
                write_set.append(
                    TypedWriteRegion(
                        sheet=proposal.sheet,
                        a1_range=proposal.cell,
                        role="output",
                        value_kind="formula",
                        unit="unknown",
                        allowed_facets=_allowed_facets("debugging", "formula"),
                        evidence=proposal.evidence,
                        confidence="high",
                        binding=False,
                    )
                )
                existing_regions.add(key)
        warnings = ["large_workbook_streaming_semantic_compilation"]
        if operation_intent.get("status") == "ambiguous":
            warnings.append("public_operation_intent_requires_model_grounding")
        if not write_set and not any(
            capability in {"visualization", "new_sheet"}
            for capability in operation_capabilities
        ):
            warnings.append("public_write_set_unresolved")
        if graph.get("scan_truncated"):
            warnings.append("public_formula_graph_scan_truncated")
        return WorkbookSemanticContract(
            schema_version="dataflow.sdk_workbook_semantic_contract.v1",
            public_input=str(path),
            instruction_sha256=hashlib.sha256(str(instruction or "").encode("utf-8")).hexdigest(),
            operation_family=operation_family,
            write_set=tuple(write_set),
            source_parameters=tuple(source_parameters),
            formula_proposals=tuple(proposals),
            formula_dependency_graph=graph,
            preservation_contract={
                "policy": "minimum_public_write_set",
                "protected_outside_write_set": [
                    "cell_values",
                    "cell_formulas",
                    "cell_styles",
                    "sheet_order",
                    "defined_names",
                    "drawings_and_charts",
                ],
                "protected_text_labels": True,
                "structural_changes_allowed": any(
                    capability in {"visualization", "new_sheet"}
                    for capability in operation_capabilities
                ),
                "candidate_ranges_are_binding": False,
                "high_confidence_ranges_are_transaction_authorized": True,
                "streaming_large_workbook": True,
            },
            formatting_contract=formatting_contract,
            output_layout_contract=output_layout_contract,
            operation_capabilities=operation_capabilities,
            operation_capability_evidence=tuple(operation_intent["evidence"]),
            warnings=tuple(warnings),
        )


def _compile_formula_dependency_graph_streaming(workbook: StreamingWorkbook) -> dict[str, Any]:
    nodes: dict[str, dict[str, Any]] = {}
    parse_errors = 0
    edge_count = 0
    truncated = False
    for sheet_name in workbook.sheet_names:
        for cell in workbook.iter_cells(sheet_name):
            if not cell.formula:
                continue
            if len(nodes) >= _MAX_FORMULA_NODES or edge_count >= _MAX_FORMULA_GRAPH_EDGES:
                truncated = True
                break
            dependencies, parse_error = _formula_dependencies(
                cell.formula,
                current_sheet=sheet_name,
                sheet_names=workbook.sheet_names,
            )
            remaining = max(0, _MAX_FORMULA_GRAPH_EDGES - edge_count)
            dependencies = dependencies[:remaining]
            edge_count += len(dependencies)
            parse_errors += int(bool(parse_error))
            nodes[f"{sheet_name}!{cell.coordinate}"] = {
                "dependencies": dependencies,
                **({"parse_error": parse_error} if parse_error else {}),
            }
        if truncated:
            break
    formula_nodes = set(nodes)
    adjacency = {
        node: [dependency for dependency in payload["dependencies"] if dependency in formula_nodes]
        for node, payload in nodes.items()
    }
    cycles = _dependency_cycles(adjacency)
    return {
        "schema_version": "dataflow.sdk_formula_dependency_graph.v1",
        "node_count": len(nodes),
        "edge_count": edge_count,
        "acyclic": not cycles,
        "cycle_count": len(cycles),
        "cycles": cycles[:20],
        "parse_error_count": parse_errors,
        "scan_truncated": truncated,
        "edge_scan_truncated": edge_count >= _MAX_FORMULA_GRAPH_EDGES,
        "edge_budget": _MAX_FORMULA_GRAPH_EDGES,
        "streaming_large_workbook": True,
        "nodes": nodes,
    }


def _streaming_formula_proposals(
    *,
    workbook: StreamingWorkbook,
    operation_family: str,
    operation_capabilities: Iterable[str] = (),
    write_set: list[TypedWriteRegion],
) -> list[FormulaProposal]:
    if not {operation_family, *operation_capabilities}.intersection(
        {"debugging", "formula_completion"}
    ):
        return []
    targets_by_sheet: dict[str, set[tuple[int, int]]] = defaultdict(set)
    for region in write_set:
        try:
            min_col, min_row, max_col, max_row = range_boundaries(region.a1_range)
        except ValueError:
            continue
        if (max_col - min_col + 1) * (max_row - min_row + 1) > _MAX_TARGET_CELLS:
            continue
        for row in range(min_row, max_row + 1):
            for column in range(min_col, max_col + 1):
                targets_by_sheet[region.sheet].add((row, column))
    proposals: list[FormulaProposal] = []
    for sheet_name, targets in targets_by_sheet.items():
        target_rows = {row for row, _ in targets}
        min_by_row = {
            row: min(column for item_row, column in targets if item_row == row) - 4
            for row in target_rows
        }
        max_by_row = {
            row: max(column for item_row, column in targets if item_row == row) + 4
            for row in target_rows
        }
        row_cells: dict[int, dict[int, StreamCell]] = defaultdict(dict)
        for cell in workbook.iter_cells(sheet_name):
            if cell.row in target_rows and max(1, min_by_row[cell.row]) <= cell.column <= max_by_row[cell.row]:
                row_cells[cell.row][cell.column] = cell
        for row, column in sorted(targets):
            target = row_cells[row].get(
                column,
                StreamCell(row, column, f"{get_column_letter(column)}{row}", None, None, 0, "n"),
            )
            left = _stream_nearest_formula(row_cells[row], column, -1)
            right = _stream_nearest_formula(row_cells[row], column, 1)
            if left is None or right is None:
                continue
            if not target.style_id or target.style_id != left.style_id or target.style_id != right.style_id:
                continue
            translated_left = _translate_formula(left.formula, left.coordinate, target.coordinate)
            translated_right = _translate_formula(right.formula, right.coordinate, target.coordinate)
            if not translated_left or not _same_formula(translated_left, translated_right):
                continue
            dependencies, _ = _formula_dependencies(
                translated_left,
                current_sheet=sheet_name,
                sheet_names=workbook.sheet_names,
            )
            proposals.append(
                FormulaProposal(
                    sheet=sheet_name,
                    cell=target.coordinate,
                    formula=translated_left,
                    rule="two_sided_formula_consensus",
                    confidence="high",
                    evidence=("explicit_public_target_range", "streamed_neighbour_translations_agree"),
                    source_cells=(left.coordinate, right.coordinate),
                    dependencies=tuple(dependencies),
                    style_id=target.style_id,
                )
            )
    return proposals[:_MAX_FORMULA_PROPOSALS]


def _streaming_audit_formula_proposals(workbook: StreamingWorkbook) -> list[FormulaProposal]:
    proposals: dict[tuple[str, str], FormulaProposal] = {}
    for sheet_name in workbook.sheet_names:
        row_number = 0
        row_cells: dict[int, StreamCell] = {}
        column_periods: dict[int, tuple[int, tuple[str, str]]] = {}
        for cell in workbook.iter_cells(sheet_name):
            if row_cells and cell.row != row_number:
                _streaming_row_outliers(
                    workbook,
                    sheet_name,
                    row_cells,
                    column_periods,
                    proposals,
                )
                row_cells = {}
            row_number = cell.row
            row_cells[cell.column] = cell
            normalized_period = _normalize_period(cell.value) if cell.formula is None else None
            if normalized_period is not None:
                column_periods[cell.column] = (cell.row, normalized_period)
            if len(proposals) >= _MAX_FORMULA_PROPOSALS:
                break
        if row_cells and len(proposals) < _MAX_FORMULA_PROPOSALS:
            _streaming_row_outliers(
                workbook,
                sheet_name,
                row_cells,
                column_periods,
                proposals,
            )
        if len(proposals) >= _MAX_FORMULA_PROPOSALS:
            break
    return list(proposals.values())[:_MAX_FORMULA_PROPOSALS]


def _streaming_row_outliers(
    workbook: StreamingWorkbook,
    sheet_name: str,
    cells: dict[int, StreamCell],
    column_periods: dict[int, tuple[int, tuple[str, str]]],
    proposals: dict[tuple[str, str], FormulaProposal],
) -> None:
    for column in sorted(cells):
        if len(proposals) >= _MAX_FORMULA_PROPOSALS:
            return
        left = cells.get(column - 1)
        target = cells.get(column)
        right = cells.get(column + 1)
        if left is None or target is None or right is None:
            continue
        periods = [column_periods.get(item.column) for item in (left, target, right)]
        if any(item is None or target.row - item[0] > 24 for item in periods):
            continue
        if not _uniform_period_sequence([item[1] for item in periods if item is not None]):
            continue
        _streaming_outlier_proposal(
            workbook,
            sheet_name,
            left,
            target,
            right,
            axis="row",
            proposals=proposals,
        )


def _streaming_outlier_proposal(
    workbook: StreamingWorkbook,
    sheet_name: str,
    before: StreamCell,
    target: StreamCell,
    after: StreamCell,
    *,
    axis: str,
    proposals: dict[tuple[str, str], FormulaProposal],
) -> None:
    if (
        not _valid_formula_proposal(before.formula)
        or not _valid_formula_proposal(after.formula)
        or not _safe_audit_target_value(target.semantic_value)
    ):
        return
    if not _streaming_audit_style_compatible(workbook, target, before, after):
        return
    translated_before = _translate_formula(before.formula, before.coordinate, target.coordinate)
    translated_after = _translate_formula(after.formula, after.coordinate, target.coordinate)
    if (
        not translated_before
        or not _same_formula(translated_before, translated_after)
        or _same_formula(translated_before, target.semantic_value)
        or any(error in translated_before.upper() for error in _FORMULA_ERROR_PREFIXES)
    ):
        return
    dependencies, parse_error = _formula_dependencies(
        translated_before,
        current_sheet=sheet_name,
        sheet_names=workbook.sheet_names,
    )
    if parse_error:
        return
    proposal = FormulaProposal(
        sheet=sheet_name,
        cell=target.coordinate,
        formula=translated_before,
        rule="two_sided_formula_consensus",
        confidence="high",
        evidence=("public_formula_outlier_consensus", f"adjacent_{axis}_translations_agree"),
        source_cells=(before.coordinate, after.coordinate),
        dependencies=tuple(dependencies),
        style_id=target.style_id,
    )
    proposals[(proposal.sheet, proposal.cell)] = proposal


def _streaming_audit_style_compatible(
    workbook: StreamingWorkbook,
    target: StreamCell,
    before: StreamCell,
    after: StreamCell,
) -> bool:
    del workbook
    return bool(
        target.style_id
        and target.style_id in {before.style_id, after.style_id}
    )


def _stream_nearest_formula(cells: dict[int, StreamCell], column: int, direction: int) -> StreamCell | None:
    for distance in range(1, 5):
        cell = cells.get(column + direction * distance)
        if cell is None:
            continue
        if cell.formula:
            return cell
        if cell.value not in (None, ""):
            break
    return None


def _translate_formula(formula: str | None, origin: str, target: str) -> str | None:
    if not formula:
        return None
    try:
        return Translator(formula, origin=origin).translate_formula(target)
    except Exception:
        return None


def _infer_unit_from_instruction(instruction: str) -> str:
    directive = public_directive_text(instruction)
    text = _normalize(directive)
    if "%" in directive or any(word in text.split() for word in ("margin", "rate", "percentage")):
        return "percent"
    if any(word in text.split() for word in ("day", "days")):
        return "days"
    if "ratio" in text or "multiple" in text:
        return "ratio"
    return "unknown"


def resolve_public_target_ranges(
    *,
    instruction: str,
    workbook_task_contract: dict[str, Any],
    sheet_names: Iterable[str],
) -> list[tuple[str, str]]:
    """Resolve only target ranges explicitly present in public task material."""

    names = list(sheet_names)
    lookup = {_normalize(name): name for name in names}
    directive = public_directive_text(instruction)
    target_sheets = _public_target_sheets(directive, workbook_task_contract, lookup)
    values: list[str] = []
    containers = [workbook_task_contract]
    nested = workbook_task_contract.get("task_contract")
    if isinstance(nested, dict):
        containers.insert(0, nested)
    for container in containers:
        constraints = container.get("excel_range_constraints")
        if not isinstance(constraints, dict):
            constraints = container
        for key in ("public_target_ranges", "public_write_set"):
            raw = constraints.get(key) if isinstance(constraints, dict) else None
            if isinstance(raw, str):
                values.append(raw)
            elif isinstance(raw, Iterable) and not isinstance(raw, (dict, bytes)):
                values.extend(str(item) for item in raw)
    values.extend(match.group("range") for match in _EXPLICIT_TARGET_RANGE_PATTERN.finditer(directive))
    values.extend(match.group("range") for match in _CONTEXTUAL_RANGE_PATTERN.finditer(directive))

    result: list[tuple[str, str]] = []
    for value in values:
        match = _TASK_RANGE_PATTERN.fullmatch(str(value).strip())
        if match is None:
            continue
        raw_sheet = str(match.group("sheet") or "").strip().strip("'")
        sheet = lookup.get(_normalize(raw_sheet), "") if raw_sheet else ""
        if raw_sheet and not sheet:
            continue
        if not sheet and len(target_sheets) == 1:
            sheet = next(iter(target_sheets))
        if not sheet and len(names) == 1:
            sheet = names[0]
        if not sheet:
            continue
        start = match.group("start").replace("$", "").upper()
        end = (match.group("end") or start).replace("$", "").upper()
        item = (sheet, start if start == end else f"{start}:{end}")
        if item not in result:
            result.append(item)
    return result


def _profile_for_compiler(path: Path, instruction: str) -> dict[str, Any]:
    from .workbook_public_profile import profile_workbook

    return profile_workbook(path, task_objective=instruction)


def _compile_write_set(
    *,
    workbook: Any,
    profile: dict[str, Any],
    instruction: str,
    operation_family: str,
    operation_capabilities: Iterable[str] = (),
    explicit_ranges: list[tuple[str, str]],
    allow_inferred_targets: bool = True,
) -> tuple[list[TypedWriteRegion], list[TypedWriteRegion]]:
    write_set: list[TypedWriteRegion] = []
    sources: list[TypedWriteRegion] = []
    explicit = set(explicit_ranges)
    capabilities = {operation_family, *operation_capabilities}
    region_family = (
        "formula_completion"
        if "formula_completion" in capabilities or "debugging" in capabilities
        else "formatting"
        if "formatting" in capabilities
        else operation_family
    )
    profile_by_sheet = {
        str(item.get("sheet")): item
        for item in profile.get("sheets") or []
        if isinstance(item, dict) and item.get("sheet") in workbook.sheetnames
    }

    for sheet, a1_range in explicit_ranges:
        write_set.append(
            _typed_region(
                workbook[sheet],
                a1_range=a1_range,
                operation_family=region_family,
                evidence=("explicit_public_target_range",),
                confidence="high",
                binding=True,
            )
        )

    for sheet_name, sheet_profile in profile_by_sheet.items():
        worksheet = workbook[sheet_name]
        for anchor in sheet_profile.get("task_label_anchors") or []:
            if not isinstance(anchor, dict):
                continue
            label_cell = str(anchor.get("cell") or "")
            label = str(anchor.get("label") or "")
            evidence = tuple(str(item) for item in anchor.get("evidence") or [])
            if "public_task_source_parameter" in evidence:
                source_cell = None
                if _valid_coordinate(label_cell):
                    source_cell = _adjacent_source(worksheet, worksheet[label_cell])
                sources.append(
                    _typed_region(
                        worksheet,
                        a1_range=source_cell.coordinate if source_cell is not None else label_cell,
                        operation_family=region_family,
                        evidence=evidence
                        + ((f"adjacent_source_value:{source_cell.coordinate}",) if source_cell is not None else ()),
                        confidence="high",
                        binding=False,
                        role="source_parameter",
                        label_cell=label_cell,
                        label=label,
                    )
                )
                continue
            if not allow_inferred_targets:
                continue
            for a1_range in anchor.get("candidate_write_ranges") or []:
                write_set.append(
                    _typed_region(
                        worksheet,
                        a1_range=str(a1_range),
                        operation_family=region_family,
                        evidence=evidence + ("public_task_named_label",),
                        confidence="medium",
                        binding=False,
                        label_cell=label_cell,
                        label=label,
                    )
                )

        if (
            not allow_inferred_targets
            or not capabilities.intersection({"debugging", "formula_completion"})
        ):
            continue
        sheet_supported = bool(sheet_profile.get("task_sheet_mentioned")) or len(workbook.sheetnames) == 1
        if not sheet_supported:
            continue
        for pattern in sheet_profile.get("adjacent_formula_patterns") or []:
            if not isinstance(pattern, dict) or not pattern.get("gap_style_verified"):
                continue
            for cell in pattern.get("gap_cells") or []:
                write_set.append(
                    _typed_region(
                        worksheet,
                        a1_range=str(cell),
                        operation_family=region_family,
                        evidence=("public_formula_run_gap", "matching_nondefault_style", "task_sheet_scope"),
                        confidence="high",
                        binding=False,
                    )
                )

    return _dedupe_write_regions(workbook, write_set), list(
        {(item.sheet, item.a1_range, item.label): item for item in sources}.values()
    )


def _compile_named_derived_column_contract(
    *,
    workbook: Any,
    instruction: str,
    operation_family: str,
    operation_capabilities: Iterable[str] = (),
) -> tuple[list[TypedWriteRegion], dict[str, Any], list[FormulaProposal]]:
    """Bind an explicitly named new table column from public headers.

    The binding is intentionally conservative: the target name must be
    explicit, the target must not already exist, and either exactly one public
    table is present or existing source headers identify one table uniquely.
    """

    if _instruction_requests_new_sheet(instruction):
        return [], {}, []
    target_header = _explicit_new_column_name(instruction)
    if not target_header:
        return [], {}, []
    tables = _openpyxl_table_bindings(workbook, instruction)
    table = _select_public_table(
        tables,
        instruction=instruction,
        excluded_headers={_normalize(target_header)},
    )
    if table is None:
        return [], {}, []
    headers = table["headers"]
    if _normalize(target_header) in {_normalize(value) for value in headers.values()}:
        return [], {}, []
    target_column = int(table["max_column"]) + 1
    if target_column > 16_384:
        return [], {}, []
    worksheet = workbook[str(table["sheet"])]
    header_row = int(table["header_row"])
    max_row = int(table["max_row"])
    column_letter = get_column_letter(target_column)
    evidence = (
        "public_explicit_new_column_name",
        "public_input_table_header_binding",
        "public_input_table_extent",
    )
    derivation = _simple_row_arithmetic_derivation(
        instruction=instruction,
        target_header=target_header,
        headers=headers,
    )
    regions = [
        TypedWriteRegion(
            sheet=worksheet.title,
            a1_range=f"{column_letter}{header_row}",
            role="output_header",
            value_kind="text",
            unit="text",
            allowed_facets=("cell_values", "cell_styles"),
            evidence=evidence,
            confidence="high",
            binding=True,
            label=target_header,
        )
    ]
    data_range = ""
    if max_row > header_row:
        data_range = f"{column_letter}{header_row + 1}:{column_letter}{max_row}"
        data_region = _typed_region(
            worksheet,
            a1_range=data_range,
            operation_family=(
                "formula_completion"
                if "formula_completion"
                in {operation_family, *operation_capabilities}
                else operation_family
            ),
            evidence=evidence + ("public_row_wise_output_extent",),
            confidence="high",
            binding=True,
            label=target_header,
        )
        if derivation and not derivation.get("formula_output_required"):
            data_region = replace(data_region, value_kind="formula_or_value")
        regions.append(data_region)
    proposals = _derived_column_formula_proposals(
        worksheet=worksheet,
        target_column=target_column,
        header_row=header_row,
        max_row=max_row,
        derivation=derivation,
    )
    target_range = (
        f"{column_letter}{header_row}:{column_letter}{max_row}"
        if max_row > header_row
        else f"{column_letter}{header_row}"
    )
    layout: dict[str, Any] = {
        "mode": "existing_table_append_derived_column",
        "binding": True,
        "source_sheet": worksheet.title,
        "source_header_row": header_row,
        "source_table_range": (
            f"{get_column_letter(int(table['min_column']))}{header_row}:"
            f"{get_column_letter(int(table['max_column']))}{max_row}"
        ),
        "target_header": target_header,
        "target_column": column_letter,
        "target_range": target_range,
        "data_start_row": header_row + 1,
        "data_end_row": max_row,
        "preserve_existing_columns": True,
        "evidence": list(evidence),
    }
    if derivation:
        layout["row_derivation"] = derivation
    return regions, layout, proposals


def _compile_categorical_row_formatting_regions(
    *,
    workbook: Any,
    instruction: str,
    operation_family: str,
    operation_capabilities: Iterable[str] = (),
) -> list[TypedWriteRegion]:
    if "formatting" not in {operation_family, *operation_capabilities}:
        return []
    table = _select_public_table(
        _openpyxl_table_bindings(workbook, instruction),
        instruction=instruction,
    )
    if table is None:
        return []
    if not _instruction_requests_record_formatting(
        instruction,
        headers=table["headers"],
    ):
        return []
    sheet_name = str(table["sheet"])
    worksheet = workbook[sheet_name]
    rows, predicates = _categorical_row_matches(
        instruction=instruction,
        headers=table["headers"],
        cells=(
            (cell.row, cell.column, cell.value)
            for row in worksheet.iter_rows(
                min_row=int(table["header_row"]) + 1,
                max_row=int(table["max_row"]),
                min_col=int(table["min_column"]),
                max_col=int(table["max_column"]),
            )
            for cell in row
        ),
    )
    return _categorical_row_regions(
        sheet_name=sheet_name,
        min_column=int(table["min_column"]),
        max_column=int(table["max_column"]),
        rows=rows,
        predicates=predicates,
        streaming=False,
    )


def _compile_named_formatting_region(
    *,
    workbook: Any,
    instruction: str,
    operation_family: str,
    operation_capabilities: Iterable[str] = (),
) -> TypedWriteRegion | None:
    if (
        "formatting" not in {operation_family, *operation_capabilities}
        and not instruction_requests_conditional_formatting(instruction)
    ):
        return None
    tables = _openpyxl_table_bindings(workbook, instruction)
    table = _select_public_table(tables, instruction=instruction)
    if table is None:
        return None
    headers: dict[int, Any] = table["headers"]
    target_column = _formatting_target_column(
        instruction,
        headers=headers,
    )
    if target_column is None:
        return None
    header_row = int(table["header_row"])
    max_row = int(table["max_row"])
    if max_row <= header_row:
        return None
    worksheet = workbook[str(table["sheet"])]
    column_letter = get_column_letter(target_column)
    return _typed_region(
        worksheet,
        a1_range=f"{column_letter}{header_row + 1}:{column_letter}{max_row}",
        operation_family="formatting",
        evidence=(
            "public_named_formatting_target",
            "public_input_table_header_binding",
            "public_input_data_extent",
        ),
        confidence="high",
        binding=True,
        label=str(headers[target_column]),
        label_cell=f"{column_letter}{header_row}",
    )


def _openpyxl_table_bindings(workbook: Any, instruction: str) -> list[dict[str, Any]]:
    tables: list[dict[str, Any]] = []
    for worksheet in workbook.worksheets:
        scopes: list[tuple[int, int, int, int, str, bool]] = []
        for table in worksheet.tables.values():
            try:
                min_column, min_row, max_column, max_row = range_boundaries(
                    str(table.ref)
                )
            except (TypeError, ValueError):
                continue
            scopes.append(
                (
                    min_column,
                    min_row,
                    max_column,
                    max_row,
                    str(getattr(table, "displayName", "") or ""),
                    True,
                )
            )
        if not scopes:
            bounds = _openpyxl_used_value_bounds(worksheet)
            if bounds is None:
                continue
            scopes.append((*bounds, "", False))

        for min_column, min_row, max_column, max_row, table_name, explicit_table in scopes:
            header_row = (
                min_row
                if explicit_table
                else _best_header_row(
                    (
                        (row, column, worksheet.cell(row=row, column=column).value)
                        for row in range(min_row, min(max_row, 20) + 1)
                        for column in range(min_column, max_column + 1)
                    ),
                    start_column=min_column,
                    end_column=max_column,
                )
            )
            headers = {
                column: worksheet.cell(row=header_row, column=column).value
                for column in range(min_column, max_column + 1)
                if worksheet.cell(row=header_row, column=column).value
                not in (None, "")
            }
            if not headers:
                continue
            tables.append(
                {
                    "sheet": worksheet.title,
                    "table_name": table_name,
                    "explicit_excel_table": explicit_table,
                    "min_column": min_column,
                    "max_column": max_column,
                    "header_row": header_row,
                    "max_row": max_row,
                    "headers": headers,
                    "mentioned_columns": _mentioned_header_columns(
                        instruction,
                        headers,
                    ),
                }
            )
    return tables


def _select_public_table(
    tables: list[dict[str, Any]],
    *,
    instruction: str,
    excluded_headers: set[str] | None = None,
) -> dict[str, Any] | None:
    if not tables:
        return None
    excluded = excluded_headers or set()
    normalized_instruction = _normalize(public_directive_text(instruction))
    ranked: list[tuple[int, dict[str, Any]]] = []
    for table in tables:
        mentioned = [
            column
            for column in table.get("mentioned_columns") or []
            if _normalize(table["headers"].get(column)) not in excluded
        ]
        sheet_signal = int(
            bool(
                _normalize(table.get("sheet"))
                and re.search(
                    rf"(?<![a-z0-9]){re.escape(_normalize(table['sheet']))}(?![a-z0-9])",
                    normalized_instruction,
                )
            )
        )
        table_name = _normalize(table.get("table_name"))
        table_signal = int(
            bool(
                table_name
                and re.search(
                    rf"(?<![a-z0-9]){re.escape(table_name)}(?![a-z0-9])",
                    normalized_instruction,
                )
            )
        )
        ranked.append(
            (len(set(mentioned)) + 4 * sheet_signal + 3 * table_signal, table)
        )
    best_score = max(score for score, _table in ranked)
    best = [table for score, table in ranked if score == best_score]
    if len(best) == 1 and (best_score > 0 or len(tables) == 1):
        return best[0]
    return None


def _mentioned_header_columns(instruction: str, headers: dict[int, Any]) -> list[int]:
    text = _normalize(public_directive_text(instruction))
    mentions: list[tuple[int, int]] = []
    for column, value in headers.items():
        header = _normalize(value)
        if not header:
            continue
        pattern = re.escape(header).replace(r"\ ", r"\s+")
        for match in re.finditer(rf"(?<![a-z0-9]){pattern}(?![a-z0-9])", text):
            mentions.append((match.start(), column))
    return [column for _position, column in sorted(mentions)]


def _formatting_target_column(instruction: str, *, headers: dict[int, Any]) -> int | None:
    directive_text = public_directive_text(instruction)
    text = _normalize(directive_text)
    letter_match = re.search(r"\bcolumn\s+([a-z]{1,3})\b", text)
    if letter_match is not None:
        try:
            column = column_index_from_string(letter_match.group(1).upper())
        except ValueError:
            column = 0
        if column in headers:
            return column
    target_clause = re.split(r"\b(?:based\s+on|if|when|whenever|where)\b", text, maxsplit=1)[0]
    target_mentions = _mentioned_header_columns(target_clause, headers)
    unique_targets = list(dict.fromkeys(target_mentions))
    if len(unique_targets) == 1:
        return unique_targets[0]
    all_mentions = list(dict.fromkeys(_mentioned_header_columns(text, headers)))
    return all_mentions[0] if len(all_mentions) == 1 else None


def _explicit_new_column_name(instruction: str) -> str:
    text = public_directive_text(instruction)
    prefix = r"\b(?:add|insert|create)\s+(?:a\s+)?(?:new\s+)?column\s+(?:named|called|titled)\s+"
    for pattern in (
        prefix + r'"(?P<name>[^"\r\n]{1,80})"',
        prefix + r"'(?P<name>[^'\r\n]{1,80})'",
        prefix
        + r"(?P<name>[A-Za-z][A-Za-z0-9 _/%&-]{0,79}?)(?=\s+(?:and|to|that|with|by|for|using|based)\b|[.,;\r\n]|$)",
    ):
        match = re.search(pattern, text, re.IGNORECASE)
        if match is not None and (name := match.group("name").strip()):
            return name
    identifier_first = re.search(
        r"\b(?:add|insert|create)\s+(?:a\s+)?(?:new\s+)?"
        r"(?P<name>[A-Za-z][A-Za-z0-9_/%&-]{0,79})\s+(?:column|field)\b",
        text,
        re.IGNORECASE,
    )
    if identifier_first is not None:
        return identifier_first.group("name")
    return ""


def _simple_row_arithmetic_derivation(
    *,
    instruction: str,
    target_header: str,
    headers: dict[int, Any],
) -> dict[str, Any]:
    directive_text = public_directive_text(instruction)
    text = _normalize(directive_text)
    expression_text = re.sub(
        r"[^a-z0-9%+\-*/=]+",
        " ",
        directive_text.casefold(),
    ).strip()
    target = _normalize(target_header)
    normalized_headers = {
        column: _normalize(value)
        for column, value in headers.items()
        if _normalize(value)
    }
    operator_words = {
        "+": "addition",
        "-": "subtraction",
        "*": "multiplication",
        "/": "division",
    }
    for left_column, left in normalized_headers.items():
        for right_column, right in normalized_headers.items():
            if left_column == right_column:
                continue
            left_pattern = re.escape(left).replace(r"\ ", r"\s+")
            right_pattern = re.escape(right).replace(r"\ ", r"\s+")
            target_pattern = re.escape(target).replace(r"\ ", r"\s+")
            equality = re.search(
                rf"(?<![a-z0-9]){target_pattern}(?![a-z0-9])\s*=\s*"
                rf"(?<![a-z0-9]){left_pattern}(?![a-z0-9])\s*(?P<operator>[+\-*/])\s*"
                rf"(?<![a-z0-9]){right_pattern}(?![a-z0-9])",
                expression_text,
            )
            operator = equality.group("operator") if equality is not None else ""
            evidence = "public_explicit_row_equation" if operator else ""
            if not operator and re.search(
                rf"\bsubtract(?:ing)?\s+{right_pattern}\s+from\s+{left_pattern}\b",
                text,
            ):
                operator = "-"
                evidence = "public_subtract_from_relation"
            if not operator and re.search(
                rf"\b(?:add|adding)\s+{left_pattern}\s+(?:and|to)\s+{right_pattern}\b",
                text,
            ):
                operator = "+"
                evidence = "public_addition_relation"
            if not operator and re.search(
                rf"\bmultipl(?:y|ying)\s+{left_pattern}\s+by\s+{right_pattern}\b",
                text,
            ):
                operator = "*"
                evidence = "public_multiplication_relation"
            if not operator and re.search(
                rf"\bdivid(?:e|ing)\s+{left_pattern}\s+by\s+{right_pattern}\b",
                text,
            ):
                operator = "/"
                evidence = "public_division_relation"
            if not operator:
                continue
            left_letter = get_column_letter(left_column)
            right_letter = get_column_letter(right_column)
            return {
                "mode": "row_wise_arithmetic",
                "target_header": target_header,
                "left_header": str(headers[left_column]),
                "left_column": left_letter,
                "operator": operator,
                "operator_kind": operator_words[operator],
                "right_header": str(headers[right_column]),
                "right_column": right_letter,
                "formula_template": f"={left_letter}{{row}}{operator}{right_letter}{{row}}",
                "formula_output_required": _instruction_requires_formula_artifact(
                    instruction
                ),
                "evidence": [evidence, "public_exact_header_binding"],
            }
    return {}


def _instruction_requires_formula_artifact(instruction: str) -> bool:
    """Separate a required Excel formula from a merely required calculation."""

    text = public_directive_text(instruction)
    return bool(
        re.search(r"\b(?:excel\s+)?formulas?\b|\bspreadsheet\s+functions?\b", text, re.IGNORECASE)
        or re.search(r"(?<!\w)=\s*[A-Z][A-Z0-9_.]*\s*\(", text)
    )


def _derived_column_formula_proposals(
    *,
    worksheet: Any,
    target_column: int,
    header_row: int,
    max_row: int,
    derivation: dict[str, Any],
) -> list[FormulaProposal]:
    if not derivation or max_row <= header_row:
        return []
    operator = str(derivation.get("operator") or "")
    left = str(derivation.get("left_column") or "")
    right = str(derivation.get("right_column") or "")
    if operator not in {"+", "-", "*", "/"} or not left or not right:
        return []
    result: list[FormulaProposal] = []
    for row in range(header_row + 1, max_row + 1):
        target = f"{get_column_letter(target_column)}{row}"
        left_cell = f"{left}{row}"
        right_cell = f"{right}{row}"
        style_id = int(worksheet[left_cell].style_id or worksheet[right_cell].style_id or 0)
        result.append(
            FormulaProposal(
                sheet=worksheet.title,
                cell=target,
                formula=f"={left_cell}{operator}{right_cell}",
                rule="explicit_row_wise_arithmetic",
                confidence="high",
                evidence=tuple(str(item) for item in derivation.get("evidence") or []),
                source_cells=(left_cell, right_cell),
                dependencies=(
                    f"{worksheet.title}!{left_cell}",
                    f"{worksheet.title}!{right_cell}",
                ),
                style_id=style_id,
            )
        )
        if len(result) >= _MAX_FORMULA_PROPOSALS:
            break
    return result


def _compile_streaming_named_derived_column_contract(
    *,
    workbook: StreamingWorkbook,
    instruction: str,
    operation_family: str,
    operation_capabilities: Iterable[str] = (),
) -> tuple[list[TypedWriteRegion], dict[str, Any], list[FormulaProposal]]:
    if _instruction_requests_new_sheet(instruction):
        return [], {}, []
    target_header = _explicit_new_column_name(instruction)
    if not target_header:
        return [], {}, []
    table = _select_public_table(
        _streaming_table_bindings(workbook, instruction),
        instruction=instruction,
        excluded_headers={_normalize(target_header)},
    )
    if table is None:
        return [], {}, []
    headers: dict[int, Any] = table["headers"]
    if _normalize(target_header) in {_normalize(value) for value in headers.values()}:
        return [], {}, []
    target_column = int(table["max_column"]) + 1
    if target_column > 16_384:
        return [], {}, []
    sheet_name = str(table["sheet"])
    header_row = int(table["header_row"])
    max_row = int(table["max_row"])
    column_letter = get_column_letter(target_column)
    evidence = (
        "public_explicit_new_column_name",
        "public_input_table_header_binding",
        "public_input_table_extent",
        "streaming_large_workbook_binding",
    )
    regions = [
        TypedWriteRegion(
            sheet=sheet_name,
            a1_range=f"{column_letter}{header_row}",
            role="output_header",
            value_kind="text",
            unit="text",
            allowed_facets=("cell_values", "cell_styles"),
            evidence=evidence,
            confidence="high",
            binding=True,
            label=target_header,
        )
    ]
    if max_row > header_row:
        regions.append(
            TypedWriteRegion(
                sheet=sheet_name,
                a1_range=f"{column_letter}{header_row + 1}:{column_letter}{max_row}",
                role="output",
            value_kind=(
                "formula"
                if "formula_completion" in {operation_family, *operation_capabilities}
                else "unknown"
            ),
                unit=_infer_unit_from_instruction(instruction),
                allowed_facets=("cell_formulas", "cell_values", "cell_styles"),
                evidence=evidence + ("public_row_wise_output_extent",),
                confidence="high",
                binding=True,
                label=target_header,
            )
        )
    derivation = _simple_row_arithmetic_derivation(
        instruction=instruction,
        target_header=target_header,
        headers=headers,
    )
    proposals = _streaming_derived_column_formula_proposals(
        workbook=workbook,
        sheet_name=sheet_name,
        target_column=target_column,
        header_row=header_row,
        max_row=max_row,
        derivation=derivation,
    )
    layout: dict[str, Any] = {
        "mode": "existing_table_append_derived_column",
        "binding": True,
        "source_sheet": sheet_name,
        "source_header_row": header_row,
        "source_table_range": (
            f"{get_column_letter(int(table['min_column']))}{header_row}:"
            f"{get_column_letter(int(table['max_column']))}{max_row}"
        ),
        "target_header": target_header,
        "target_column": column_letter,
        "target_range": (
            f"{column_letter}{header_row}:{column_letter}{max_row}"
            if max_row > header_row
            else f"{column_letter}{header_row}"
        ),
        "data_start_row": header_row + 1,
        "data_end_row": max_row,
        "preserve_existing_columns": True,
        "evidence": list(evidence),
    }
    if derivation:
        layout["row_derivation"] = derivation
    return regions, layout, proposals


def _compile_streaming_categorical_row_formatting_regions(
    *,
    workbook: StreamingWorkbook,
    instruction: str,
    operation_family: str,
    operation_capabilities: Iterable[str] = (),
) -> list[TypedWriteRegion]:
    if "formatting" not in {operation_family, *operation_capabilities}:
        return []
    table = _select_public_table(
        _streaming_table_bindings(workbook, instruction),
        instruction=instruction,
    )
    if table is None:
        return []
    if not _instruction_requests_record_formatting(
        instruction,
        headers=table["headers"],
    ):
        return []
    sheet_name = str(table["sheet"])
    rows, predicates = _categorical_row_matches(
        instruction=instruction,
        headers=table["headers"],
        cells=(
            (cell.row, cell.column, cell.semantic_value)
            for cell in workbook.iter_cells(sheet_name)
            if int(table["header_row"]) < cell.row <= int(table["max_row"])
            and int(table["min_column"]) <= cell.column <= int(table["max_column"])
        ),
    )
    return _categorical_row_regions(
        sheet_name=sheet_name,
        min_column=int(table["min_column"]),
        max_column=int(table["max_column"]),
        rows=rows,
        predicates=predicates,
        streaming=True,
    )


def _compile_streaming_named_formatting_region(
    *,
    workbook: StreamingWorkbook,
    instruction: str,
    operation_family: str,
    operation_capabilities: Iterable[str] = (),
) -> TypedWriteRegion | None:
    if (
        "formatting" not in {operation_family, *operation_capabilities}
        and not instruction_requests_conditional_formatting(instruction)
    ):
        return None
    table = _select_public_table(
        _streaming_table_bindings(workbook, instruction),
        instruction=instruction,
    )
    if table is None:
        return None
    headers: dict[int, Any] = table["headers"]
    target_column = _formatting_target_column(instruction, headers=headers)
    if target_column is None:
        return None
    header_row = int(table["header_row"])
    max_row = int(table["max_row"])
    if max_row <= header_row:
        return None
    column_letter = get_column_letter(target_column)
    return TypedWriteRegion(
        sheet=str(table["sheet"]),
        a1_range=f"{column_letter}{header_row + 1}:{column_letter}{max_row}",
        role="output",
        value_kind="format",
        unit=_infer_unit_from_instruction(instruction),
        allowed_facets=("cell_styles",),
        evidence=(
            "public_named_formatting_target",
            "public_input_table_header_binding",
            "public_input_data_extent",
            "streaming_large_workbook_binding",
        ),
        confidence="high",
        binding=True,
        label_cell=f"{column_letter}{header_row}",
        label=str(headers[target_column]),
    )


def _instruction_requests_record_formatting(
    instruction: str,
    *,
    headers: dict[int, Any],
) -> bool:
    text = _normalize(public_directive_text(instruction))
    if not _instruction_has_style_action(text):
        return False
    if re.search(r"\b(?:entire|full|whole)?\s*(?:rows?|records?|entries)\b", text):
        return True
    # A table's leading public header is its row-entity label in the absence
    # of an explicit row noun.  The dataset establishes that entity through
    # its public schema; the compiler keeps no business-entity vocabulary.
    if not headers:
        return False
    leading_header = _normalize(headers[min(headers)])
    leading_pattern = re.escape(leading_header).replace(r"\ ", r"\s+")
    return bool(
        leading_header
        and re.search(
            rf"(?<![a-z0-9]){leading_pattern}(?![a-z0-9])",
            text,
        )
    )


def _categorical_row_matches(
    *,
    instruction: str,
    headers: dict[int, Any],
    cells: Iterable[tuple[int, int, Any]],
) -> tuple[list[int], list[dict[str, Any]]]:
    normalized_instruction = f" {_normalize(public_directive_text(instruction))} "
    ignored_values = {
        "background",
        "black",
        "blue",
        "bold",
        "color",
        "colour",
        "fill",
        "font",
        "green",
        "italic",
        "red",
        "text",
        "white",
        "yellow",
    }
    mentioned: dict[int, dict[str, set[int]]] = defaultdict(lambda: defaultdict(set))
    display_values: dict[tuple[int, str], str] = {}
    for row, column, value in cells:
        if column not in headers or not isinstance(value, str) or value.startswith("="):
            continue
        normalized = _normalize(value)
        if (
            len(normalized) < 2
            or len(normalized) > 80
            or normalized in ignored_values
            or f" {normalized} " not in normalized_instruction
        ):
            continue
        mentioned[column][normalized].add(int(row))
        display_values[(column, normalized)] = value
    if not mentioned or len(mentioned) > 4:
        return [], []
    qualifying_rows: set[int] | None = None
    predicates: list[dict[str, Any]] = []
    for column in sorted(mentioned):
        column_rows = set().union(*mentioned[column].values())
        qualifying_rows = column_rows if qualifying_rows is None else qualifying_rows & column_rows
        predicates.append(
            {
                "column": get_column_letter(column),
                "header": str(headers[column]),
                "values": [
                    display_values[(column, value)]
                    for value in sorted(mentioned[column])
                ],
            }
        )
    rows = sorted(qualifying_rows or set())
    return rows, predicates


def _categorical_row_regions(
    *,
    sheet_name: str,
    min_column: int,
    max_column: int,
    rows: list[int],
    predicates: list[dict[str, Any]],
    streaming: bool,
) -> list[TypedWriteRegion]:
    width = max(0, max_column - min_column + 1)
    if not rows or not predicates or width * len(rows) > _MAX_TARGET_CELLS:
        return []
    runs: list[tuple[int, int]] = []
    start = previous = rows[0]
    for row in rows[1:]:
        if row == previous + 1:
            previous = row
            continue
        runs.append((start, previous))
        start = previous = row
    runs.append((start, previous))
    evidence = (
        "public_record_formatting_request",
        "public_input_categorical_predicate_match",
        "public_input_table_row_extent",
    )
    if streaming:
        evidence += ("streaming_large_workbook_binding",)
    label = "; ".join(
        f"{item['header']}={','.join(str(value) for value in item['values'])}"
        for item in predicates
    )
    first_column = get_column_letter(min_column)
    last_column = get_column_letter(max_column)
    return [
        TypedWriteRegion(
            sheet=sheet_name,
            a1_range=f"{first_column}{start_row}:{last_column}{end_row}",
            role="output",
            value_kind="format",
            unit="unknown",
            allowed_facets=("cell_styles",),
            evidence=evidence,
            confidence="high",
            binding=True,
            label=label,
        )
        for start_row, end_row in runs
    ]


def _streaming_table_bindings(
    workbook: StreamingWorkbook,
    instruction: str,
) -> list[dict[str, Any]]:
    tables: list[dict[str, Any]] = []
    for sheet_name in workbook.sheet_names:
        bounds = _streaming_used_value_bounds(workbook, sheet_name)
        if bounds is None:
            continue
        min_column, min_row, max_column, max_row = bounds
        header_cells = [
            (cell.row, cell.column, cell.semantic_value)
            for cell in workbook.iter_cells(sheet_name)
            if min_row <= cell.row <= min(max_row, 20)
            and min_column <= cell.column <= max_column
        ]
        header_row = _best_header_row(
            header_cells,
            start_column=min_column,
            end_column=max_column,
        )
        headers = {
            column: value
            for row, column, value in header_cells
            if row == header_row and value not in (None, "")
        }
        if not headers:
            continue
        tables.append(
            {
                "sheet": sheet_name,
                "min_column": min_column,
                "max_column": max_column,
                "header_row": header_row,
                "max_row": max_row,
                "headers": headers,
                "mentioned_columns": _mentioned_header_columns(instruction, headers),
            }
        )
    return tables


def _streaming_derived_column_formula_proposals(
    *,
    workbook: StreamingWorkbook,
    sheet_name: str,
    target_column: int,
    header_row: int,
    max_row: int,
    derivation: dict[str, Any],
) -> list[FormulaProposal]:
    if not derivation or max_row <= header_row:
        return []
    operator = str(derivation.get("operator") or "")
    left = str(derivation.get("left_column") or "")
    right = str(derivation.get("right_column") or "")
    try:
        left_column = column_index_from_string(left)
        right_column = column_index_from_string(right)
    except ValueError:
        return []
    styles: dict[tuple[int, int], int] = {
        (cell.row, cell.column): int(cell.style_id or 0)
        for cell in workbook.iter_cells(sheet_name)
        if header_row < cell.row <= max_row and cell.column in {left_column, right_column}
    }
    result: list[FormulaProposal] = []
    for row in range(header_row + 1, max_row + 1):
        target = f"{get_column_letter(target_column)}{row}"
        left_cell = f"{left}{row}"
        right_cell = f"{right}{row}"
        result.append(
            FormulaProposal(
                sheet=sheet_name,
                cell=target,
                formula=f"={left_cell}{operator}{right_cell}",
                rule="explicit_row_wise_arithmetic",
                confidence="high",
                evidence=tuple(str(item) for item in derivation.get("evidence") or []),
                source_cells=(left_cell, right_cell),
                dependencies=(f"{sheet_name}!{left_cell}", f"{sheet_name}!{right_cell}"),
                style_id=styles.get((row, left_column), styles.get((row, right_column), 0)),
            )
        )
        if len(result) >= _MAX_FORMULA_PROPOSALS:
            break
    return result


def _dedupe_write_regions(workbook: Any, regions: list[TypedWriteRegion]) -> list[TypedWriteRegion]:
    deduped: dict[tuple[str, str, str], TypedWriteRegion] = {}
    for item in regions:
        key = (item.sheet, item.a1_range, item.role)
        current = deduped.get(key)
        if current is None or (item.binding, item.confidence == "high") > (
            current.binding,
            current.confidence == "high",
        ):
            deduped[key] = item
    ordered = sorted(
        deduped.values(),
        key=lambda item: (workbook.sheetnames.index(item.sheet), range_boundaries(item.a1_range)[1:3]),
    )
    return ordered


def _dedupe_formula_proposals(proposals: list[FormulaProposal]) -> list[FormulaProposal]:
    result: dict[tuple[str, str], FormulaProposal] = {}
    for proposal in proposals:
        result[(proposal.sheet, proposal.cell)] = proposal
    return list(result.values())[:_MAX_FORMULA_PROPOSALS]


def _audit_formula_outlier_regions(
    workbook: Any,
    existing_regions: list[TypedWriteRegion],
) -> list[TypedWriteRegion]:
    existing = {
        (region.sheet, row, column)
        for region in existing_regions
        for row, column in _bounded_region_coordinates(region.a1_range)
    }
    result: list[TypedWriteRegion] = []
    seen: set[tuple[str, str]] = set()
    for worksheet in workbook.worksheets:
        formula_cells = {
            (int(cell.row), int(cell.column)): cell
            for cell in getattr(worksheet, "_cells", {}).values()
            if not isinstance(cell, MergedCell) and _is_formula(cell.value)
        }
        for (row, column), before in sorted(formula_cells.items()):
            # Generic audits may extend a metric across adjacent periods, but
            # must not infer one metric's formula from the rows above/below.
            # Adjacent rows may share a style while deliberately using
            # different calculations.
            for axis, target_row, target_column, after_key in (
                ("row", row, column + 1, (row, column + 2)),
            ):
                after = formula_cells.get(after_key)
                if after is None or (worksheet.title, target_row, target_column) in existing:
                    continue
                if not _valid_formula_proposal(before.value) or not _valid_formula_proposal(
                    after.value
                ):
                    continue
                target = worksheet.cell(row=target_row, column=target_column)
                if (
                    not _normal_audit_outlier_supported(before, target, after)
                    or not _audit_period_sequence_supported(
                        worksheet,
                        before,
                        target,
                        after,
                        axis=axis,
                    )
                ):
                    continue
                translated_before = _translate(before, target)
                translated_after = _translate(after, target)
                if (
                    not translated_before
                    or not _same_formula(translated_before, translated_after)
                    or _same_formula(translated_before, target.value)
                    or any(error in translated_before.upper() for error in _FORMULA_ERROR_PREFIXES)
                ):
                    continue
                key = (worksheet.title, target.coordinate)
                if key in seen:
                    continue
                result.append(
                    _typed_region(
                        worksheet,
                        a1_range=target.coordinate,
                        operation_family="debugging",
                        evidence=(
                            "public_formula_outlier_consensus",
                            f"adjacent_{axis}_translations_agree",
                            f"source_cells:{before.coordinate},{after.coordinate}",
                        ),
                        confidence="high",
                        binding=False,
                    )
                )
                seen.add(key)
                if len(result) >= _MAX_FORMULA_PROPOSALS:
                    return result
    return result


def _bounded_region_coordinates(a1_range: str) -> list[tuple[int, int]]:
    try:
        min_col, min_row, max_col, max_row = range_boundaries(a1_range)
    except ValueError:
        return []
    if (max_col - min_col + 1) * (max_row - min_row + 1) > _MAX_TARGET_CELLS:
        return []
    return [
        (row, column)
        for row in range(min_row, max_row + 1)
        for column in range(min_col, max_col + 1)
    ]


def _normal_audit_outlier_supported(before: Any, target: Any, after: Any) -> bool:
    if isinstance(target, MergedCell) or not _safe_audit_target_value(target.value):
        return False
    target_style = int(target.style_id or 0)
    return bool(
        target_style
        and target_style in {int(before.style_id or 0), int(after.style_id or 0)}
    )


def _audit_period_sequence_supported(
    worksheet: Any,
    before: Any,
    target: Any,
    after: Any,
    *,
    axis: str,
) -> bool:
    if axis == "row":
        periods = [
            _nearest_period_header(
                worksheet,
                axis="column",
                index=cell.column,
                before=target.row,
            )
            for cell in (before, target, after)
        ]
    else:
        periods = [
            _nearest_period_header(
                worksheet,
                axis="row",
                index=cell.row,
                before=target.column,
            )
            for cell in (before, target, after)
        ]
    return bool(
        all(periods)
        and _uniform_period_sequence(
            [(item.normalized_period, item.kind) for item in periods if item is not None]
        )
    )


def _uniform_period_sequence(periods: list[tuple[str, str]]) -> bool:
    if len(periods) != 3 or len({kind for _value, kind in periods}) != 1:
        return False
    ordinals = [_period_ordinal(value, kind) for value, kind in periods]
    if any(item is None for item in ordinals):
        return False
    first, second, third = (int(item) for item in ordinals if item is not None)
    return first != second and second - first == third - second


def _period_ordinal(value: str, kind: str) -> int | None:
    if kind == "quarter":
        match = re.fullmatch(r"(20\d{2})-Q([1-4])", value)
        return int(match.group(1)) * 4 + int(match.group(2)) if match else None
    if kind in {"month", "date"}:
        match = re.match(r"(20\d{2})-(0[1-9]|1[0-2])", value)
        return int(match.group(1)) * 12 + int(match.group(2)) if match else None
    if kind == "year":
        match = re.match(r"(20\d{2})", value)
        return int(match.group(1)) if match else None
    return None


def _safe_audit_target_value(value: Any) -> bool:
    if value in (None, "") or isinstance(value, (int, float)) and not isinstance(value, bool):
        return True
    return isinstance(value, str) and (
        value.startswith("=")
        or value.startswith("'=")
        or any(error in value.upper() for error in _FORMULA_ERROR_PREFIXES)
    )


def _typed_region(
    worksheet: Any,
    *,
    a1_range: str,
    operation_family: str,
    evidence: tuple[str, ...],
    confidence: str,
    binding: bool,
    role: str = "output",
    label_cell: str = "",
    label: str = "",
) -> TypedWriteRegion:
    value_kind = _value_kind(operation_family)
    return TypedWriteRegion(
        sheet=str(worksheet.title),
        a1_range=str(a1_range).replace("$", "").upper(),
        role=role,
        value_kind=value_kind,
        unit=_infer_unit(worksheet, a1_range, label),
        allowed_facets=_allowed_facets(operation_family, value_kind),
        evidence=tuple(dict.fromkeys(evidence)),
        confidence=confidence,
        binding=bool(binding),
        label_cell=label_cell,
        label=label,
        period_axis=tuple(_period_axis(worksheet, a1_range, label_cell=label_cell)),
    )


def _compile_formula_proposals(
    *,
    workbook: Any,
    instruction: str,
    operation_family: str,
    operation_capabilities: Iterable[str] = (),
    write_set: list[TypedWriteRegion],
) -> list[FormulaProposal]:
    proposals: dict[tuple[str, str], FormulaProposal] = {}
    if not {operation_family, *operation_capabilities}.intersection(
        {"debugging", "formula_completion"}
    ):
        return []
    for region in write_set:
        if region.confidence != "high" or region.value_kind != "formula":
            continue
        worksheet = workbook[region.sheet]
        for cell in _region_cells(worksheet, region.a1_range):
            if isinstance(cell, MergedCell):
                continue
            proposal = _formula_consensus(
                worksheet,
                cell,
                region,
                instruction=instruction,
            )
            if proposal is not None:
                proposals[(proposal.sheet, proposal.cell)] = proposal
    for proposal in _explicit_link_proposals(workbook, instruction):
        proposals[(proposal.sheet, proposal.cell)] = proposal
    return list(proposals.values())[:_MAX_FORMULA_PROPOSALS]


def _formula_consensus(
    worksheet: Any,
    target: Any,
    region: TypedWriteRegion,
    *,
    instruction: str,
) -> FormulaProposal | None:
    if _target_precedes_instruction_period(target, region, instruction):
        return None
    axes = (
        ("row", target.row, target.column),
        ("column", target.column, target.row),
    )
    for axis, fixed, position in axes:
        left = _nearest_formula(worksheet, axis=axis, fixed=fixed, position=position, direction=-1)
        right = _nearest_formula(worksheet, axis=axis, fixed=fixed, position=position, direction=1)
        if left is None or right is None:
            continue
        if abs(_axis_position(left, axis) - position) > 4 or abs(_axis_position(right, axis) - position) > 4:
            continue
        if not _valid_formula_proposal(left.value) or not _valid_formula_proposal(
            right.value
        ):
            continue
        if not _style_compatible(target, (left, right)):
            continue
        translated_left = _translate(left, target)
        translated_right = _translate(right, target)
        if (
            _valid_formula_proposal(translated_left)
            and _same_formula(translated_left, translated_right)
        ):
            dependencies, _ = _formula_dependencies(
                translated_left,
                current_sheet=worksheet.title,
                sheet_names=worksheet.parent.sheetnames,
            )
            return FormulaProposal(
                sheet=worksheet.title,
                cell=target.coordinate,
                formula=translated_left,
                rule="two_sided_formula_consensus",
                confidence="high",
                evidence=region.evidence + (f"{axis}_neighbour_translations_agree",),
                source_cells=(left.coordinate, right.coordinate),
                dependencies=tuple(dependencies),
                style_id=int(target.style_id or left.style_id or 0),
            )

    row_anchors = [
        worksheet.cell(target.row, column)
        for column in range(max(1, target.column - 24), min(worksheet.max_column, target.column + 24) + 1)
        if column != target.column and _is_formula(worksheet.cell(target.row, column).value)
    ]
    if len(row_anchors) < 2 or not region.period_axis or not _formula_family_consistent(row_anchors):
        return None
    if (
        _is_base_period_measure(region.label)
        and target.column < min(item.column for item in row_anchors)
    ):
        return None
    nearest = min(row_anchors, key=lambda item: abs(item.column - target.column))
    translated = _translate(nearest, target)
    if not _valid_formula_proposal(translated) or not _style_compatible(target, row_anchors):
        return None
    dependencies, _ = _formula_dependencies(
        translated,
        current_sheet=worksheet.title,
        sheet_names=worksheet.parent.sheetnames,
    )
    return FormulaProposal(
        sheet=worksheet.title,
        cell=target.coordinate,
        formula=translated,
        rule="period_aligned_formula_extension",
        confidence="high",
        evidence=region.evidence + ("two_or_more_consistent_row_formula_seeds", "public_period_header"),
        source_cells=tuple(item.coordinate for item in row_anchors[:8]),
        dependencies=tuple(dependencies),
        style_id=int(target.style_id or nearest.style_id or 0),
    )


def _compile_formula_dependency_graph(workbook: Any) -> dict[str, Any]:
    nodes: dict[str, dict[str, Any]] = {}
    parse_errors = 0
    scanned = 0
    truncated = False
    edge_scan_truncated = False
    edge_count = 0
    for worksheet in workbook.worksheets:
        for cell in getattr(worksheet, "_cells", {}).values():
            if not _is_formula(cell.value):
                continue
            if scanned >= _MAX_FORMULA_NODES:
                truncated = True
                break
            scanned += 1
            dependencies, parse_error = _formula_dependencies(
                str(cell.value),
                current_sheet=worksheet.title,
                sheet_names=workbook.sheetnames,
            )
            remaining_edges = max(0, _MAX_FORMULA_GRAPH_EDGES - edge_count)
            if len(dependencies) > remaining_edges:
                dependencies = dependencies[:remaining_edges]
                edge_scan_truncated = True
            edge_count += len(dependencies)
            parse_errors += int(bool(parse_error))
            key = f"{worksheet.title}!{cell.coordinate}"
            nodes[key] = {
                "dependencies": dependencies,
                **({"parse_error": parse_error} if parse_error else {}),
            }
            if edge_count >= _MAX_FORMULA_GRAPH_EDGES:
                edge_scan_truncated = True
                truncated = True
                break
        if truncated:
            break
    formula_nodes = set(nodes)
    adjacency = {
        node: [dependency for dependency in payload["dependencies"] if dependency in formula_nodes]
        for node, payload in nodes.items()
    }
    cycles = _dependency_cycles(adjacency)
    return {
        "schema_version": "dataflow.sdk_formula_dependency_graph.v1",
        "node_count": len(nodes),
        "edge_count": edge_count,
        "acyclic": not cycles,
        "cycle_count": len(cycles),
        "cycles": cycles[:20],
        "parse_error_count": parse_errors,
        "scan_truncated": truncated,
        "edge_scan_truncated": edge_scan_truncated,
        "edge_budget": _MAX_FORMULA_GRAPH_EDGES,
        "nodes": nodes,
    }


def _formula_dependencies(
    formula: str,
    *,
    current_sheet: str,
    sheet_names: Iterable[str],
) -> tuple[list[str], str | None]:
    lookup = {_normalize(name): name for name in sheet_names}
    dependencies: list[str] = []
    try:
        tokens = Tokenizer(formula).items
    except Exception as exc:
        return [], f"{type(exc).__name__}: {exc}"
    for token in tokens:
        if str(getattr(token, "subtype", "")).upper() != "RANGE":
            continue
        value = str(getattr(token, "value", "") or "").strip()
        if not value or "[" in value or "]" in value:
            continue
        sheet = current_sheet
        reference = value
        if "!" in value:
            raw_sheet, reference = value.rsplit("!", 1)
            sheet = lookup.get(_normalize(raw_sheet.strip("'")), "")
            if not sheet:
                continue
        reference = reference.replace("$", "")
        if not re.fullmatch(r"[A-Z]{1,3}[1-9][0-9]*(?::[A-Z]{1,3}[1-9][0-9]*)?", reference, re.IGNORECASE):
            continue
        try:
            min_col, min_row, max_col, max_row = range_boundaries(reference)
        except ValueError:
            continue
        area = (max_col - min_col + 1) * (max_row - min_row + 1)
        if area > _MAX_DEPENDENCIES_PER_FORMULA:
            dependencies.append(f"{sheet}!{reference.upper()}")
            continue
        for row in range(min_row, max_row + 1):
            for column in range(min_col, max_col + 1):
                dependencies.append(f"{sheet}!{get_column_letter(column)}{row}")
    return list(dict.fromkeys(dependencies))[:_MAX_DEPENDENCIES_PER_FORMULA], None


def _dependency_cycles(adjacency: dict[str, list[str]]) -> list[list[str]]:
    state: dict[str, int] = {}
    cycles: list[list[str]] = []
    cycle_keys: set[tuple[str, ...]] = set()
    for root in adjacency:
        if state.get(root, 0) != 0:
            continue
        path: list[str] = [root]
        path_index = {root: 0}
        state[root] = 1
        stack: list[tuple[str, Any]] = [(root, iter(adjacency.get(root, [])))]
        while stack:
            node, dependencies = stack[-1]
            try:
                dependency = next(dependencies)
            except StopIteration:
                stack.pop()
                state[node] = 2
                path_index.pop(node, None)
                if path and path[-1] == node:
                    path.pop()
                continue
            if dependency not in adjacency:
                continue
            dependency_state = state.get(dependency, 0)
            if dependency_state == 0:
                state[dependency] = 1
                path_index[dependency] = len(path)
                path.append(dependency)
                stack.append((dependency, iter(adjacency.get(dependency, []))))
                continue
            if dependency_state != 1 or dependency not in path_index:
                continue
            cycle = path[path_index[dependency] :] + [dependency]
            members = cycle[:-1]
            if not members:
                continue
            rotations = [tuple(members[index:] + members[:index]) for index in range(len(members))]
            key = min(rotations)
            if key not in cycle_keys:
                cycle_keys.add(key)
                cycles.append(cycle)
    return cycles


def _period_axis(worksheet: Any, a1_range: str, *, label_cell: str) -> list[PeriodBinding]:
    try:
        min_col, min_row, max_col, max_row = range_boundaries(a1_range)
    except ValueError:
        return []
    label_row = worksheet[label_cell].row if _valid_coordinate(label_cell) else min_row
    bindings: list[PeriodBinding] = []
    if max_col > min_col or max_row == min_row:
        for column in range(min_col, max_col + 1):
            match = _nearest_period_header(worksheet, axis="column", index=column, before=label_row)
            if match:
                bindings.append(match)
    if not bindings and max_row > min_row:
        label_column = worksheet[label_cell].column if _valid_coordinate(label_cell) else min_col
        for row in range(min_row, max_row + 1):
            match = _nearest_period_header(worksheet, axis="row", index=row, before=label_column)
            if match:
                bindings.append(match)
    return bindings


def _nearest_period_header(worksheet: Any, *, axis: str, index: int, before: int) -> PeriodBinding | None:
    for offset in range(1, 65):
        row = before - offset if axis == "column" else index
        column = index if axis == "column" else before - offset
        if row < 1 or column < 1:
            continue
        cell = worksheet.cell(row=row, column=column)
        normalized = _resolve_period_header(worksheet, cell)
        if normalized is None:
            continue
        period, kind = normalized
        if (
            kind == "year"
            and re.fullmatch(r"20\d{2}", period)
            and isinstance(cell.value, (int, str))
            and (
                isinstance(cell.value, int)
                or str(cell.value).strip().startswith("=")
            )
            and not _numeric_year_header_supported(
                worksheet,
                cell,
                axis=axis,
                resolved_year=int(period),
            )
        ):
            continue
        return PeriodBinding(
            axis=axis,
            index=index,
            header_cell=cell.coordinate,
            raw_value=str(cell.value),
            normalized_period=period,
            kind=kind,
            confidence=(
                "high"
                if isinstance(cell.value, (date, datetime, int))
                or str(cell.value or "").strip().startswith("=")
                else "medium"
            ),
        )
    return None


def _resolve_period_header(
    worksheet: Any,
    cell: Any,
    *,
    visited: frozenset[tuple[str, str]] = frozenset(),
    depth: int = 0,
) -> tuple[str, str] | None:
    """Resolve a bounded set of formula-linked public period headers."""

    if depth >= _MAX_PERIOD_REFERENCE_DEPTH:
        return None
    key = (str(worksheet.title), str(cell.coordinate))
    if key in visited:
        return None
    value = cell.value
    normalized = _normalize_period(value)
    if normalized is not None:
        return normalized
    formula = str(value or "").strip()
    if not formula.startswith("="):
        return None
    next_visited = visited | {key}

    month_shift = _PERIOD_MONTH_SHIFT_PATTERN.fullmatch(formula)
    if month_shift:
        reference = _resolve_period_reference(
            worksheet,
            "=" + month_shift.group("reference"),
            visited=next_visited,
            depth=depth + 1,
        )
        if reference is None:
            return None
        period, kind = reference
        if kind not in {"month", "date"}:
            return None
        match = re.match(r"(?P<year>20\d{2})-(?P<month>0[1-9]|1[0-2])", period)
        if not match:
            return None
        month_index = (
            int(match.group("year")) * 12
            + int(match.group("month"))
            - 1
            + int(month_shift.group("months"))
        )
        return f"{month_index // 12:04d}-{month_index % 12 + 1:02d}", "month"

    return _resolve_period_reference(
        worksheet,
        formula,
        visited=next_visited,
        depth=depth + 1,
    )


def _resolve_period_reference(
    worksheet: Any,
    formula: str,
    *,
    visited: frozenset[tuple[str, str]],
    depth: int,
) -> tuple[str, str] | None:
    match = _PERIOD_REFERENCE_PATTERN.fullmatch(formula)
    if not match:
        return None
    sheet_name = match.group("quoted_sheet") or match.group("plain_sheet")
    if sheet_name:
        sheet_name = sheet_name.replace("''", "'").strip()
        if sheet_name not in worksheet.parent.sheetnames:
            return None
        source_sheet = worksheet.parent[sheet_name]
    else:
        source_sheet = worksheet
    source = source_sheet[f"{match.group('column').upper()}{match.group('row')}"]
    resolved = _resolve_period_header(
        source_sheet,
        source,
        visited=visited,
        depth=depth,
    )
    if resolved is None or not match.group("offset"):
        return resolved
    amount = int(match.group("offset"))
    if match.group("operator") == "-":
        amount *= -1
    period, kind = resolved
    if kind == "year":
        year = re.fullmatch(r"(?P<year>20\d{2})(?P<status>[AEP]?)", period)
        if not year:
            return None
        return f"{int(year.group('year')) + amount}{year.group('status')}", kind
    if kind == "date":
        try:
            return (date.fromisoformat(period) + timedelta(days=amount)).isoformat(), kind
        except ValueError:
            return None
    return None


def _normalize_period(value: Any) -> tuple[str, str] | None:
    if isinstance(value, datetime):
        return value.date().isoformat(), "date"
    if isinstance(value, date):
        return value.isoformat(), "date"
    if isinstance(value, int) and 1900 <= value <= 2100:
        return str(value), "year"
    if isinstance(value, (int, float)):
        # Ordinary model values such as 20 or 30 must not be reinterpreted as
        # two-digit years while searching upward for a period header.
        return None
    text = str(value or "").strip()
    if not text or text.startswith("=") or text.startswith("'="):
        return None
    quarter = _QUARTER_PATTERN.search(text)
    if quarter:
        raw_year = quarter.group("year") or quarter.group("year_first")
        raw_quarter = quarter.group("quarter") or quarter.group("quarter_last")
        year = int(raw_year)
        year = year if year >= 1900 else 2000 + year
        return f"{year}-{raw_quarter.upper()}", "quarter"
    year_match = _YEAR_PATTERN.search(text)
    if year_match:
        year = int(year_match.group("year"))
        year = year if year >= 1900 else 2000 + year
        status = str(year_match.group("status") or "").upper()
        return f"{year}{status}", "year"
    for pattern, month in (
        (r"\bjan(?:uary)?\b", 1), (r"\bfeb(?:ruary)?\b", 2),
        (r"\bmar(?:ch)?\b", 3), (r"\bapr(?:il)?\b", 4),
        (r"\bmay\b", 5), (r"\bjun(?:e)?\b", 6),
        (r"\bjul(?:y)?\b", 7), (r"\baug(?:ust)?\b", 8),
        (r"\bsep(?:tember)?\b", 9), (r"\boct(?:ober)?\b", 10),
        (r"\bnov(?:ember)?\b", 11), (r"\bdec(?:ember)?\b", 12),
    ):
        if re.search(pattern, text, re.IGNORECASE):
            year_match = re.search(r"(?<!\d)(20\d{2}|\d{2})(?!\d)", text)
            if year_match:
                year = int(year_match.group(1))
                year = year if year >= 1900 else 2000 + year
                return f"{year}-{month:02d}", "month"
    return None


def _explicit_link_proposals(workbook: Any, instruction: str) -> list[FormulaProposal]:
    lookup = {_normalize(name): name for name in workbook.sheetnames}
    proposals: list[FormulaProposal] = []
    for match in _LINK_PATTERN.finditer(public_directive_text(instruction or "")):
        target_name = lookup.get(_normalize(match.group("target")))
        source_name = lookup.get(_normalize(match.group("source")))
        if not target_name or not source_name:
            continue
        labels = [
            item.strip(" ,")
            for item in re.split(r"\s*(?:,|\band\b)\s*", match.group("labels"), flags=re.IGNORECASE)
            if len(_normalize(item)) >= 3
        ]
        for label in labels:
            target_labels = _find_labels(workbook[target_name], label, exact=True)
            source_labels = _find_labels(workbook[source_name], label, exact=False)
            if len(target_labels) != 1 or len(source_labels) != 1:
                continue
            target = _adjacent_target(workbook[target_name], target_labels[0])
            source = _adjacent_source(workbook[source_name], source_labels[0])
            if target is None or source is None:
                continue
            escaped = source_name.replace("'", "''")
            formula = f"='{escaped}'!${get_column_letter(source.column)}${source.row}"
            proposals.append(
                FormulaProposal(
                    sheet=target_name,
                    cell=target.coordinate,
                    formula=formula,
                    rule="explicit_cross_sheet_link",
                    confidence="high",
                    evidence=(
                        f"public_instruction_link:{label}",
                        f"target_label:{target_labels[0].coordinate}",
                        f"source_label:{source_labels[0].coordinate}",
                    ),
                    source_cells=(f"{source_name}!{source.coordinate}",),
                    dependencies=(f"{source_name}!{source.coordinate}",),
                    style_id=int(target.style_id or 0),
                )
            )
    return proposals


def _find_labels(worksheet: Any, label: str, *, exact: bool) -> list[Any]:
    expected = _normalize(label)
    matches = [
        cell
        for cell in list(getattr(worksheet, "_cells", {}).values())[:100_000]
        if not isinstance(cell, MergedCell)
        and isinstance(cell.value, str)
        and not _is_formula(cell.value)
        and (_normalize(cell.value) == expected if exact else expected in _normalize(cell.value))
    ]
    if exact or not matches:
        return matches
    smallest = min(len(_normalize(cell.value)) for cell in matches)
    return [cell for cell in matches if len(_normalize(cell.value)) == smallest]


def _adjacent_target(worksheet: Any, label: Any) -> Any | None:
    candidates: list[tuple[int, Any]] = []
    for distance in range(1, 4):
        for cell, base in (
            (worksheet.cell(label.row, label.column + distance), 8),
            (worksheet.cell(label.row + distance, label.column), 6),
        ):
            if isinstance(cell, MergedCell) or cell.value not in (None, ""):
                continue
            score = base - distance + 3 * int(int(cell.style_id or 0) != 0)
            candidates.append((score, cell))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (-item[0], item[1].row, item[1].column))
    return candidates[0][1] if candidates[0][0] >= 8 else None


def _adjacent_source(worksheet: Any, label: Any) -> Any | None:
    for distance in range(1, 7):
        cell = worksheet.cell(label.row, label.column + distance)
        if not isinstance(cell, MergedCell) and cell.value not in (None, ""):
            return cell
    for distance in range(1, 4):
        cell = worksheet.cell(label.row + distance, label.column)
        if not isinstance(cell, MergedCell) and cell.value not in (None, ""):
            return cell
    return None


def _public_target_sheets(
    instruction: str,
    workbook_task_contract: dict[str, Any],
    lookup: dict[str, str],
) -> set[str]:
    raw_values: list[str] = []
    containers = [workbook_task_contract]
    nested = workbook_task_contract.get("task_contract")
    if isinstance(nested, dict):
        containers.insert(0, nested)
    for container in containers:
        constraints = container.get("excel_range_constraints")
        if isinstance(constraints, dict):
            raw = constraints.get("public_target_sheets") or []
            raw_values.extend([raw] if isinstance(raw, str) else [str(item) for item in raw])
    raw_values.extend(match.group("sheet") for match in _TARGET_SHEET_PATTERN.finditer(instruction or ""))
    return {
        resolved
        for value in raw_values
        if (resolved := lookup.get(_normalize(str(value).strip().strip("'"))))
    }


def instruction_requests_conditional_formatting(instruction: str) -> bool:
    """Return whether public text requires a value-dependent Excel style rule.

    Static styling of a publicly identified category remains a normal style
    edit.  This predicate is deliberately narrower: it recognizes
    an explicit conditional-format request or a style action controlled by a
    comparative/if clause whose result should keep updating with cell values.
    """

    text = public_directive_text(instruction or "").casefold()
    if re.search(r"\bconditional\s+format(?:ting)?\b", text):
        return True
    for clause in re.split(r"(?<=[.!?])\s+|\n+|;", text):
        style_action = re.search(
            r"\b(?:highlight|background|font\s+colou?r|fill\s+colou?r|"
            r"colou?r\s+(?:the\s+)?cells?|format\s+(?:the\s+)?cells?)\b",
            clause,
        )
        conditional_clause = re.search(
            r"\b(?:if|when|whenever|above|below|greater\s+than|less\s+than|"
            r"at\s+least|at\s+most|between|top\s+\d+|bottom\s+\d+|average|"
            r"threshold)\b",
            clause,
        )
        if style_action and conditional_clause:
            return True
    return False


def _compile_formatting_contract(
    instruction: str,
    *,
    operation_capabilities: Iterable[str] = (),
) -> dict[str, Any]:
    if (
        "formatting" not in set(operation_capabilities)
        or not instruction_requests_conditional_formatting(instruction)
    ):
        return {}
    text = public_directive_text(instruction or "")
    normalized = text.casefold()
    condition_kind = "public_expression"
    if re.search(r"\babove\s+(?:the\s+)?average\b", normalized):
        condition_kind = "above_average"
    elif re.search(r"\bbelow\s+(?:the\s+)?average\b", normalized):
        condition_kind = "below_average"
    elif re.search(r"\bbetween\b", normalized):
        condition_kind = "between"
    elif re.search(r"\b(?:greater|less|at\s+least|at\s+most|threshold)\b", normalized):
        condition_kind = "threshold_comparison"
    excerpt = next(
        (
            sentence.strip()
            for sentence in re.split(r"(?<=[.!?])\s+|\n+", text)
            if instruction_requests_conditional_formatting(sentence)
        ),
        text.strip(),
    )
    return {
        "mode": "dynamic_conditional_formatting",
        "binding": True,
        "condition_kind": condition_kind,
        "public_condition_excerpt": excerpt[:320],
        "required_artifact": "excel_conditional_format_rule",
        "static_cell_style_only_is_insufficient": True,
        "evidence": ["public_value_dependent_style_instruction"],
    }


def _compile_output_layout_contract(
    *,
    workbook: Any,
    instruction: str,
    operation_family: str,
    operation_capabilities: Iterable[str] = (),
) -> dict[str, Any]:
    capabilities = {operation_family, *operation_capabilities}
    output_start_cell = _explicit_output_start_cell(instruction)
    if "row_reorder" in capabilities:
        table = _select_public_table(
            _openpyxl_table_bindings(workbook, instruction),
            instruction=instruction,
        )
        if table is None:
            return {}
        return _row_reorder_layout_payload(
            source_sheet=str(table["sheet"]),
            min_column=int(table["min_column"]),
            min_row=int(table["header_row"]),
            max_column=int(table["max_column"]),
            max_row=int(table["max_row"]),
        )
    if "new_sheet" not in capabilities:
        return {}
    table = _select_public_table(
        _openpyxl_table_bindings(workbook, instruction),
        instruction=instruction,
    )
    if table is None:
        return {}
    worksheet = workbook[str(table["sheet"])]
    span = _explicit_source_column_span(instruction)
    if span is None:
        min_column = int(table["min_column"])
        max_column = int(table["max_column"])
        header_row = int(table["header_row"])
        named_columns = _explicit_named_source_columns(
            instruction,
            worksheet=worksheet,
            header_row=header_row,
            min_column=min_column,
            max_column=max_column,
        )
        if not named_columns:
            return {}
        return _named_output_layout_payload(
            source_sheet=worksheet.title,
            header_row=header_row,
            selected_columns=named_columns,
            output_start_cell=output_start_cell,
        )
    start_column, end_column, evidence = span
    header_row = _best_header_row(
        (
            (row, column, worksheet.cell(row=row, column=column).value)
            for row in range(1, min(int(worksheet.max_row or 1), 20) + 1)
            for column in range(start_column, end_column + 1)
        ),
        start_column=start_column,
        end_column=end_column,
    )
    headers = [
        worksheet.cell(row=header_row, column=column).value
        for column in range(start_column, end_column + 1)
    ]
    return _output_layout_payload(
        source_sheet=worksheet.title,
        start_column=start_column,
        end_column=end_column,
        header_row=header_row,
        headers=headers,
        evidence=evidence,
        output_start_cell=output_start_cell,
    )


def _compile_streaming_output_layout_contract(
    *,
    workbook: StreamingWorkbook,
    instruction: str,
    operation_family: str,
    operation_capabilities: Iterable[str] = (),
) -> dict[str, Any]:
    capabilities = {operation_family, *operation_capabilities}
    output_start_cell = _explicit_output_start_cell(instruction)
    tables = _streaming_table_bindings(workbook, instruction)
    if "row_reorder" in capabilities and workbook.sheet_names:
        table = _select_public_table(tables, instruction=instruction)
        if table is None:
            return {}
        return _row_reorder_layout_payload(
            source_sheet=str(table["sheet"]),
            min_column=int(table["min_column"]),
            min_row=int(table["header_row"]),
            max_column=int(table["max_column"]),
            max_row=int(table["max_row"]),
        )
    if "new_sheet" not in capabilities or not workbook.sheet_names:
        return {}
    table = _select_public_table(tables, instruction=instruction)
    if table is None:
        return {}
    source_sheet = str(table["sheet"])
    span = _explicit_source_column_span(instruction)
    if span is None:
        min_column = int(table["min_column"])
        min_row = int(table["header_row"])
        max_column = int(table["max_column"])
        max_row = int(table["max_row"])
        header_cells = [
            (cell.row, cell.column, cell.semantic_value)
            for cell in workbook.iter_cells(source_sheet)
            if min_row <= cell.row <= min(max_row, 20)
            and min_column <= cell.column <= max_column
        ]
        header_row = _best_header_row(
            header_cells,
            start_column=min_column,
            end_column=max_column,
        )
        header_values = {
            column: value
            for row, column, value in header_cells
            if row == header_row
        }
        named_columns = _explicit_named_source_columns_from_values(
            instruction,
            headers=header_values,
        )
        if not named_columns:
            return {}
        return _named_output_layout_payload(
            source_sheet=source_sheet,
            header_row=header_row,
            selected_columns=[
                (column, header_values[column])
                for column in named_columns
            ],
            streaming=True,
            output_start_cell=output_start_cell,
        )
    start_column, end_column, evidence = span
    selected_cells = [
        (cell.row, cell.column, cell.semantic_value)
        for cell in workbook.iter_cells(source_sheet)
        if cell.row <= 20 and start_column <= cell.column <= end_column
    ]
    header_row = _best_header_row(
        selected_cells,
        start_column=start_column,
        end_column=end_column,
    )
    values = {
        (row, column): value
        for row, column, value in selected_cells
    }
    headers = [
        values.get((header_row, column))
        for column in range(start_column, end_column + 1)
    ]
    return _output_layout_payload(
        source_sheet=source_sheet,
        start_column=start_column,
        end_column=end_column,
        header_row=header_row,
        headers=headers,
        evidence=evidence + ":streaming",
        output_start_cell=output_start_cell,
    )


def _explicit_output_start_cell(instruction: str) -> str:
    """Return an output anchor only when active public text binds one."""

    text = public_directive_text(instruction)
    cell = r"(?P<cell>\$?[A-Z]{1,3}\$?[1-9][0-9]*)"
    patterns = (
        rf"\b(?:start(?:ing)?|begin(?:ning)?)\s+"
        rf"(?:(?:the|this)\s+)?(?:(?:output|table|results?)\s+)?"
        rf"(?:at|from|in)\s+(?:cell\s+)?{cell}",
        rf"\b(?:place|put|write)\s+(?:the\s+)?(?:output|table|results?)\s+"
        rf"(?:at|from|in)\s+(?:cell\s+)?{cell}",
    )
    for pattern in patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match is not None:
            return match.group("cell").replace("$", "").upper()
    return ""


def _explicit_source_column_span(instruction: str) -> tuple[int, int, str] | None:
    patterns = (
        (
            "explicit_public_column_span",
            r"\bcolumns?\s+(?P<start>[A-Z]{1,3})\s*(?:through|to|[-\u2013\u2014:])\s*"
            r"(?:columns?\s+)?(?P<end>[A-Z]{1,3})\b",
        ),
        (
            "explicit_public_through_column_span",
            r"\bthrough\s+columns?\s+(?P<start>[A-Z]{1,3})\s*"
            r"(?:through|to|[-\u2013\u2014:])\s*(?:columns?\s+)?(?P<end>[A-Z]{1,3})\b",
        ),
    )
    for evidence, pattern in patterns:
        match = re.search(pattern, public_directive_text(instruction), re.IGNORECASE)
        if match is None:
            continue
        try:
            start = column_index_from_string(match.group("start").upper())
            end = column_index_from_string(match.group("end").upper())
        except ValueError:
            continue
        if 1 <= start <= end <= 16_384:
            return start, end, evidence
    return None


def _explicit_named_source_columns(
    instruction: str,
    *,
    worksheet: Any,
    header_row: int,
    min_column: int,
    max_column: int,
) -> list[tuple[int, Any]]:
    headers = {
        column: worksheet.cell(row=header_row, column=column).value
        for column in range(min_column, max_column + 1)
    }
    return [
        (column, headers[column])
        for column in _explicit_named_source_columns_from_values(
            instruction,
            headers=headers,
        )
    ]


def _explicit_named_source_columns_from_values(
    instruction: str,
    *,
    headers: dict[int, Any],
) -> list[int]:
    text = _normalize(public_directive_text(instruction))
    if not re.search(r"\b(?:copy|move|list|display|put|write)\b", text):
        return []
    if not re.search(r"\b(?:along\s+)?with\s+(?:the\s+)?headers?\b", text):
        return []
    if re.search(
        r"\b(?:calculate|compute|derive|multiply|divide|subtract|sum|average|difference|rate)\b",
        text,
    ):
        return []
    mentioned: list[tuple[int, int]] = []
    for column, value in headers.items():
        header = _normalize(value)
        if not header:
            continue
        escaped = re.escape(header).replace(r"\ ", r"\s+")
        matches = [
            *re.finditer(rf"\b{escaped}\s+column\b", text),
            *re.finditer(rf"\bcolumn\s+(?:named\s+|titled\s+)?{escaped}\b", text),
        ]
        if matches:
            mentioned.append((min(match.start() for match in matches), column))
    return [column for _position, column in sorted(mentioned)]


def _best_header_row(
    cells: Iterable[tuple[int, int, Any]],
    *,
    start_column: int,
    end_column: int,
) -> int:
    counts: dict[int, int] = defaultdict(int)
    for row, column, value in cells:
        if 1 <= row <= 20 and start_column <= column <= end_column and value not in (None, ""):
            counts[row] += 1
    if not counts:
        return 1
    return min(counts, key=lambda row: (-counts[row], row))


def _output_layout_payload(
    *,
    source_sheet: str,
    start_column: int,
    end_column: int,
    header_row: int,
    headers: list[Any],
    evidence: str,
    output_start_cell: str = "",
) -> dict[str, Any]:
    width = end_column - start_column + 1
    payload = {
        "mode": "new_sheet_explicit_column_projection",
        "binding": True,
        "source_sheet": source_sheet,
        "source_header_row": header_row,
        "source_columns": [
            get_column_letter(column)
            for column in range(start_column, end_column + 1)
        ],
        "source_headers": headers,
        "output_start_binding": bool(output_start_cell),
        "output_start_policy": (
            "exact_public_cell" if output_start_cell else "unbound_by_public_instruction"
        ),
        "output_column_count": width,
        "output_columns": [get_column_letter(column) for column in range(1, width + 1)],
        "include_only_selected_source_columns": True,
        "preserve_source_column_order": True,
        "preserve_source_values": False,
        "evidence": [evidence, "public_new_sheet_request"],
    }
    if output_start_cell:
        payload["output_start_cell"] = output_start_cell
        payload["evidence"].append("public_output_start_cell")
    return payload


def _named_output_layout_payload(
    *,
    source_sheet: str,
    header_row: int,
    selected_columns: list[tuple[int, Any]],
    streaming: bool = False,
    output_start_cell: str = "",
) -> dict[str, Any]:
    width = len(selected_columns)
    evidence = [
        "public_named_source_columns_with_headers",
        "public_new_sheet_request",
    ]
    if streaming:
        evidence.append("streaming_large_workbook")
    payload = {
        "mode": "new_sheet_explicit_column_projection",
        "binding": True,
        "source_sheet": source_sheet,
        "source_header_row": header_row,
        "source_columns": [
            get_column_letter(column)
            for column, _value in selected_columns
        ],
        "source_headers": [value for _column, value in selected_columns],
        "output_start_binding": bool(output_start_cell),
        "output_start_policy": (
            "exact_public_cell" if output_start_cell else "unbound_by_public_instruction"
        ),
        "output_column_count": width,
        "output_columns": [get_column_letter(column) for column in range(1, width + 1)],
        "include_only_selected_source_columns": True,
        "preserve_source_column_order": True,
        "preserve_source_values": True,
        "evidence": evidence,
    }
    if output_start_cell:
        payload["output_start_cell"] = output_start_cell
        payload["evidence"].append("public_output_start_cell")
    return payload


def _openpyxl_used_value_bounds(worksheet: Any) -> tuple[int, int, int, int] | None:
    coordinates = [
        (cell.column, cell.row)
        for cell in getattr(worksheet, "_cells", {}).values()
        if not isinstance(cell, MergedCell) and cell.value not in (None, "")
    ]
    if not coordinates:
        return None
    columns = [column for column, _row in coordinates]
    rows = [row for _column, row in coordinates]
    return min(columns), min(rows), max(columns), max(rows)


def _streaming_used_value_bounds(
    workbook: StreamingWorkbook,
    sheet_name: str,
) -> tuple[int, int, int, int] | None:
    min_column = min_row = None
    max_column = max_row = 0
    for cell in workbook.iter_cells(sheet_name):
        if cell.semantic_value in (None, ""):
            continue
        min_column = cell.column if min_column is None else min(min_column, cell.column)
        min_row = cell.row if min_row is None else min(min_row, cell.row)
        max_column = max(max_column, cell.column)
        max_row = max(max_row, cell.row)
    if min_column is None or min_row is None:
        return None
    return min_column, min_row, max_column, max_row


def _row_reorder_layout_payload(
    *,
    source_sheet: str,
    min_column: int,
    min_row: int,
    max_column: int,
    max_row: int,
) -> dict[str, Any]:
    return {
        "mode": "existing_table_row_reorder",
        "binding": True,
        "source_sheet": source_sheet,
        "table_range": (
            f"{get_column_letter(min_column)}{min_row}:"
            f"{get_column_letter(max_column)}{max_row}"
        ),
        "header_row": min_row,
        "data_start_row": min_row + 1,
        "preserve_header": True,
        "preserve_data_row_multiset": True,
        "evidence": ["public_sort_or_row_order_instruction", "public_input_used_range"],
    }


def _operation_family(instruction: str) -> str:
    return str(extract_workbook_intent(instruction)["primary"])


def _operation_capabilities(instruction: str, *, primary: str | None = None) -> tuple[str, ...]:
    intent = extract_workbook_intent(instruction)
    ordered = [primary or str(intent["primary"]), *intent["capabilities"]]
    return tuple(dict.fromkeys(item for item in ordered if item))


def _instruction_requests_visualization(instruction: str) -> bool:
    return "visualization" in extract_workbook_intent(instruction)["capabilities"]


def _instruction_requests_new_sheet(instruction: str) -> bool:
    return "new_sheet" in extract_workbook_intent(instruction)["capabilities"]


def _instruction_requests_row_reorder(instruction: str) -> bool:
    return "row_reorder" in extract_workbook_intent(instruction)["capabilities"]


def _instruction_has_style_action(instruction: str) -> bool:
    return "formatting" in extract_workbook_intent(instruction)["capabilities"]


def _instruction_has_formula_construction(instruction: str) -> bool:
    return "formula_completion" in extract_workbook_intent(instruction)["capabilities"]


def _value_kind(operation_family: str) -> str:
    return {
        "visualization": "chart",
        "formatting": "format",
        "debugging": "formula",
        "formula_completion": "formula",
        "new_sheet": "mixed",
        "row_reorder": "mixed",
    }.get(operation_family, "unknown")


def _allowed_facets(operation_family: str, value_kind: str) -> tuple[str, ...]:
    if operation_family == "formatting":
        return ("cell_styles",)
    if operation_family == "visualization":
        return ("charts", "drawings")
    if operation_family == "new_sheet":
        return ("sheet_set", "cell_values", "cell_formulas", "cell_styles", "charts", "drawings")
    if value_kind == "formula":
        return ("cell_formulas", "cell_values", "cell_styles")
    return ("cell_values", "cell_formulas", "cell_styles")


def _infer_unit(worksheet: Any, a1_range: str, label: str) -> str:
    text = _normalize(label)
    formats = [str(cell.number_format or "") for cell in _region_cells(worksheet, a1_range)[:64]]
    if "%" in label or any(word in text.split() for word in ("margin", "rate", "percentage")) or any("%" in item for item in formats):
        return "percent"
    if any(word in text.split() for word in ("day", "days")):
        return "days"
    if any(is_date_format(item) for item in formats if item):
        return "date"
    if any(symbol in item for item in formats for symbol in ("$", "€", "£", "¥")):
        return "currency"
    if "ratio" in text or "multiple" in text:
        return "ratio"
    if "count" in text or text.startswith("number of"):
        return "count"
    return "unknown"


def _region_cells(worksheet: Any, a1_range: str) -> list[Any]:
    try:
        min_col, min_row, max_col, max_row = range_boundaries(a1_range)
    except ValueError:
        return []
    cells: list[Any] = []
    for row in range(min_row, max_row + 1):
        for column in range(min_col, max_col + 1):
            if len(cells) >= _MAX_TARGET_CELLS:
                return cells
            cells.append(worksheet.cell(row=row, column=column))
    return cells


def _nearest_formula(worksheet: Any, *, axis: str, fixed: int, position: int, direction: int) -> Any | None:
    for distance in range(1, 5):
        candidate_position = position + direction * distance
        if candidate_position < 1:
            break
        cell = worksheet.cell(
            row=fixed if axis == "row" else candidate_position,
            column=candidate_position if axis == "row" else fixed,
        )
        if _is_formula(cell.value):
            return cell
        if cell.value not in (None, ""):
            break
    return None


def _axis_position(cell: Any, axis: str) -> int:
    return int(cell.column if axis == "row" else cell.row)


def _style_compatible(target: Any, anchors: Iterable[Any]) -> bool:
    anchor_list = list(anchors)
    target_style = int(target.style_id or 0)
    styles = [int(item.style_id or 0) for item in anchor_list]
    if target_style and styles.count(target_style) >= min(2, len(styles)):
        return True
    target_format = str(target.number_format or "General")
    return target_format.casefold() != "general" and sum(
        str(item.number_format or "General") == target_format for item in anchor_list
    ) >= min(2, len(anchor_list))


def _formula_family_consistent(anchors: list[Any]) -> bool:
    ordered = sorted(anchors, key=lambda item: item.column)
    checked = 0
    for left, right in zip(ordered, ordered[1:]):
        translated = _translate(left, right)
        if translated is None:
            continue
        checked += 1
        if not _same_formula(translated, right.value):
            return False
    return checked >= 1


def _translate(source: Any, target: Any) -> str | None:
    if not _is_formula(source.value):
        return None
    try:
        return Translator(str(source.value), origin=source.coordinate).translate_formula(target.coordinate)
    except Exception:
        return None


def _same_formula(left: Any, right: Any) -> bool:
    return _formula_key(left) == _formula_key(right) and _is_formula(left) and _is_formula(right)


def _valid_formula_proposal(value: Any) -> bool:
    text = str(value or "").strip()
    return bool(
        text.startswith("=")
        and len(text) > 1
        and not re.match(r"^=\s*[*\/^&,)]", text)
        and not any(error in text.upper() for error in _FORMULA_ERROR_PREFIXES)
    )


def _target_precedes_instruction_period(
    target: Any,
    region: TypedWriteRegion,
    instruction: str,
) -> bool:
    requested_years = _instruction_years_for_region(instruction, region)
    if not requested_years:
        return False
    binding = next(
        (
            item
            for item in region.period_axis
            if item.axis == "column" and item.index == int(target.column)
        ),
        None,
    )
    if binding is None:
        return False
    match = re.match(r"(20\d{2})", binding.normalized_period)
    return bool(match and int(match.group(1)) < min(requested_years))


def _instruction_years_for_region(
    instruction: str,
    region: TypedWriteRegion,
) -> list[int]:
    text = public_directive_text(instruction or "")
    lowered = text.casefold()
    anchors = [item for item in (region.label, region.sheet) if str(item).strip()]
    for anchor in anchors:
        start = lowered.find(str(anchor).casefold())
        if start < 0:
            continue
        left = max(text.rfind(".", 0, start), text.rfind("\n", 0, start)) + 1
        period = text.find(".", start)
        newline = text.find("\n", start)
        ends = [item for item in (period, newline) if item >= 0]
        right = min(ends) if ends else len(text)
        years = _explicit_years(text[left:right])
        if years:
            return years
    return []


def _explicit_years(text: str) -> list[int]:
    source = text or ""
    raw_years = [
        *(match.group(1) for match in re.finditer(r"\bfy\s*(\d{2})(?:[aep])?\b", source, re.IGNORECASE)),
        *(
            match.group(1)
            for match in re.finditer(r"(?<![A-Za-z0-9$])(20\d{2})(?!\d)", source)
        ),
        *(
            match.group(1)
            for match in re.finditer(
                r"(?<![A-Za-z0-9$])(\d{2})[aep]\b",
                source,
                re.IGNORECASE,
            )
        ),
    ]
    return [int(item) if int(item) >= 1900 else 2000 + int(item) for item in raw_years]


def _is_base_period_measure(label: str) -> bool:
    normalized = _normalize(label)
    return any(
        token in normalized.split()
        for token in ("change", "changes", "growth", "variance", "delta", "yoy", "mom", "qoq")
    )


def _numeric_year_header_supported(
    worksheet: Any,
    cell: Any,
    *,
    axis: str,
    resolved_year: int | None = None,
) -> bool:
    neighbours: list[Any]
    if axis == "column":
        neighbours = [
            worksheet.cell(cell.row, column)
            for column in (cell.column - 1, cell.column + 1)
            if column >= 1
        ]
    else:
        neighbours = [
            worksheet.cell(row, cell.column)
            for row in (cell.row - 1, cell.row + 1)
            if row >= 1
        ]
    value = int(resolved_year if resolved_year is not None else cell.value)
    for item in neighbours:
        normalized = _resolve_period_header(worksheet, item)
        if normalized is None:
            continue
        period, kind = normalized
        if kind == "year" and re.fullmatch(r"20\d{2}", period):
            if abs(int(period) - value) == 1:
                return True
    return False


def _formula_key(value: Any) -> str:
    text = str(value or "").strip().replace(" ", "")
    if text.startswith("=+"):
        text = "=" + text[2:]
    return text.casefold()


def _is_formula(value: Any) -> bool:
    return isinstance(value, str) and value.startswith("=")


def _normalize(value: Any) -> str:
    return re.sub(r"[^a-z0-9%]+", " ", str(value or "").casefold()).strip()


def _valid_coordinate(value: str) -> bool:
    return bool(re.fullmatch(r"[A-Z]{1,3}[1-9][0-9]*", str(value or "").replace("$", "").upper()))


def _coordinate_in_range(coordinate: str, a1_range: str) -> bool:
    from openpyxl.utils.cell import coordinate_to_tuple

    try:
        min_col, min_row, max_col, max_row = range_boundaries(a1_range)
        row, column = coordinate_to_tuple(coordinate)
    except ValueError:
        return False
    return min_row <= row <= max_row and min_col <= column <= max_col
