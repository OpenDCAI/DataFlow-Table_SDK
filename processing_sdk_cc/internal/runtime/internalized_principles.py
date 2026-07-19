from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterable


@dataclass(frozen=True)
class InternalizedPrinciple:
    id: str
    title: str
    modality: str
    principle: str
    prompt_hook: str

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


CORE_INTERNALIZED_PRINCIPLES: tuple[InternalizedPrinciple, ...] = (
    InternalizedPrinciple(
        id="output_contract_first",
        title="Output contract first",
        modality="any",
        principle="Bind final artifact name, schema/order, workbook target range, and allowed mutation scope before code generation.",
        prompt_hook="Before writing code, state the output contract and keep the final write/projection/range aligned to it.",
    ),
    InternalizedPrinciple(
        id="public_evidence_first",
        title="Public evidence first",
        modality="any",
        principle="Join keys, group keys, sort keys, formulas, and workbook ranges must come from public files or task text.",
        prompt_hook="Collect public evidence before applying a lesson; if evidence is missing, inspect instead of guessing.",
    ),
    InternalizedPrinciple(
        id="operation_lifecycle_ledger",
        title="Operation lifecycle ledger",
        modality="csv",
        principle="Track current-result grain and columns after each public operation.",
        prompt_hook="For multi-step CSV tasks, use explicit r1/r2/r3 intermediates and record column lifecycle before final projection.",
    ),
    InternalizedPrinciple(
        id="table_context_compression",
        title="Table context compression",
        modality="any",
        principle="Compress large tables/workbooks around public anchors: relevant sheets, ranges, columns, keys, formats, formulas, and sample rows.",
        prompt_hook="Do not reason over a raw full table dump; build a compact evidence packet that preserves addresses, schema, formats, formulas, and candidate keys needed by the task.",
    ),
    InternalizedPrinciple(
        id="structured_intermediate_state",
        title="Structured intermediate state",
        modality="any",
        principle="Use executable intermediate table/workbook states as reasoning checkpoints instead of relying only on prose reasoning.",
        prompt_hook="After each nontrivial filter/join/groupby/sort/range/formula step, inspect the intermediate shape/schema/range before final synthesis.",
    ),
    InternalizedPrinciple(
        id="candidate_selection_external_feedback",
        title="Candidate selection with external feedback",
        modality="any",
        principle="When multiple candidate scripts or repairs exist, select using execution, artifact existence, schema/order, provenance, and public validators only.",
        prompt_hook="Never choose a candidate by self-confidence alone; use sandbox results and public checks, with offline scorer reserved for post-finalization analysis.",
    ),
    InternalizedPrinciple(
        id="input_usage_ledger",
        title="Input usage ledger",
        modality="csv",
        principle=(
            "For multi-input CSV tasks, every input table used for joins, payload columns, or final projection must "
            "be tied to a public rule, requested output column, or explicit merge-all instruction."
        ),
        prompt_hook=(
            "Maintain an input usage ledger: inspect extra files if useful, but do not merge or output payload "
            "columns from an input that is not cited by the task/rules/output contract."
        ),
    ),
    InternalizedPrinciple(
        id="code_hygiene_before_repair",
        title="Code hygiene before repair",
        modality="any",
        principle="Path, argparse, output filename, helper columns, dependency/API compatibility, and duplicate columns are first-class checks.",
        prompt_hook="Fix deterministic code hygiene issues before changing table semantics.",
    ),
    InternalizedPrinciple(
        id="workbook_target_binding",
        title="Workbook target binding",
        modality="xlsx",
        principle="Workbook tasks must bind target sheet/range/style/formula route from the real workbook state.",
        prompt_hook="Inspect workbook sheets/ranges and the sheet-role policy; use isolated templates for structure/style only and edit only the public target region.",
    ),
    InternalizedPrinciple(
        id="bounded_repair",
        title="Bounded repair",
        modality="any",
        principle="A repair must be scoped to execution failure or a precise public evidence blocker.",
        prompt_hook="For code that already executes, patch only the failing block, final projection, output path, or declared repair scope.",
    ),
    InternalizedPrinciple(
        id="preserve_known_good",
        title="Preserve known-good behavior",
        modality="any",
        principle="New lessons and sanitizers must not rewrite artifacts that already satisfy public runtime checks.",
        prompt_hook="Do not broaden repairs or add clever reinterpretations when current public checks pass.",
    ),
)


def build_internalized_principles_context(
    *,
    modality: str | None,
    max_items: int = 12,
) -> dict[str, object]:
    selected = [
        principle
        for principle in CORE_INTERNALIZED_PRINCIPLES
        if principle.modality in {"any", modality or ""}
    ][:max_items]
    return {
        "schema_version": "dataflow.sdk_internalized_principles.v1",
        "modality": modality or "",
        "principles": [principle.to_dict() for principle in selected],
        "prompt_hooks": [principle.prompt_hook for principle in selected],
        "runtime_policy": [
            "internalized principles are compact workflow behavior, not task-specific patches",
            "external lessons may refine a principle only when public evidence and deny gates allow it",
            "preservation of already-correct samples has priority over broad repair",
        ],
    }


def internalized_principles_manifest() -> dict[str, object]:
    return {
        "schema_version": "dataflow.sdk_internalized_principles_manifest.v1",
        "principle_count": len(CORE_INTERNALIZED_PRINCIPLES),
        "principles": [principle.to_dict() for principle in CORE_INTERNALIZED_PRINCIPLES],
    }


def write_internalized_principles_manifest(path: str | Path) -> None:
    Path(path).write_text(
        json.dumps(internalized_principles_manifest(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def principle_ids(principles: Iterable[InternalizedPrinciple] = CORE_INTERNALIZED_PRINCIPLES) -> set[str]:
    return {principle.id for principle in principles}
