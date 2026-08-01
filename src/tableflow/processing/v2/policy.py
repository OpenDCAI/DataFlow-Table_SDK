"""General-capability boundary for the production Processing workflow."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True)
class GeneralCapabilityPolicy:
    public_evidence_only: bool = True
    finalizer_modes: tuple[str, ...] = ("contract_only", "off")
    allowed_improvements: tuple[str, ...] = (
        "prompt_or_contract_clarification",
        "public_profile_enrichment",
        "semantic_or_physical_planning",
        "public_only_validation",
        "bounded_model_repair",
        "artifact_preservation",
    )
    forbidden_runtime_behaviors: tuple[str, ...] = (
        "task_id_branching",
        "gold_or_evaluator_derived_repair",
        "expected_or_template_answer_copying",
        "domain_column_answer_patch",
        "semantic_finalizer_output_mutation",
        "benchmark_specific_script_replay_in_production",
    )
    principles: tuple[str, ...] = (
        "cost optimization cannot change task semantics",
        "validators may reject or request repair but cannot invent answers",
        "repair scope must be supported by public task, profile, code, or execution evidence",
        "known-good workbook cells, formulas, styles, and resources remain unchanged outside the public target",
        "benchmark correctness is measured separately from runtime acceptance",
    )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


DEFAULT_GENERAL_CAPABILITY_POLICY = GeneralCapabilityPolicy()
