from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable

from .evidence_normalization import expand_public_evidence, missing_public_evidence


@dataclass(frozen=True)
class SkillSpec:
    id: str
    title: str
    modality: str
    families: tuple[str, ...]
    trigger_terms: tuple[str, ...]
    purpose: str
    workflow_hooks: tuple[str, ...]
    required_public_evidence: tuple[str, ...] = ()
    allowed_repair_scopes: tuple[str, ...] = ()
    deny_terms: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class SkillMatch:
    skill: SkillSpec
    score: float
    matched_terms: tuple[str, ...]
    missing_evidence: tuple[str, ...]
    denied_by_terms: tuple[str, ...]

    @property
    def eligible(self) -> bool:
        return not self.missing_evidence and not self.denied_by_terms

    def to_prompt_item(self) -> dict[str, Any]:
        return {
            "skill_id": self.skill.id,
            "title": self.skill.title,
            "modality": self.skill.modality,
            "families": list(self.skill.families),
            "eligible": self.eligible,
            "score": round(float(self.score), 4),
            "matched_terms": list(self.matched_terms),
            "missing_evidence": list(self.missing_evidence),
            "denied_by_terms": list(self.denied_by_terms),
            "purpose": self.skill.purpose if self.eligible else "",
            "workflow_hooks": list(self.skill.workflow_hooks) if self.eligible else [],
            "allowed_repair_scopes": list(self.skill.allowed_repair_scopes),
        }


CORE_SKILLS: tuple[SkillSpec, ...] = (
    SkillSpec(
        id="csv_lifecycle_ledger",
        title="CSV lifecycle ledger",
        modality="csv",
        families=("schema_projection", "multi_step", "code_hygiene"),
        trigger_terms=("rule", "rules", "output all columns", "retain all columns", "delete", "drop", "split", "add column"),
        purpose="Keep row grain and column lifecycle stable across multi-rule CSV transformations.",
        workflow_hooks=(
            "name every public rule result r1/r2/r3",
            "record retained/deleted/created/helper columns after each rule",
            "project only the final public current-result columns immediately before gt.csv",
        ),
        required_public_evidence=("output schema",),
        allowed_repair_scopes=("final_projection", "helper_column_removal", "schema_alignment"),
    ),
    SkillSpec(
        id="join_key_auditor",
        title="Join key auditor",
        modality="csv",
        families=("join", "entity_matching"),
        trigger_terms=("join", "merge", "match", "lookup", "corresponding", "key"),
        purpose="Bind join keys/how/cardinality from public tables before downstream aggregation or projection.",
        workflow_hooks=(
            "list left/right keys and normalization function",
            "check unmatched counts and row-count bounds",
            "avoid deduplication or occurrence pairing unless public text requires it",
        ),
        required_public_evidence=("left table", "right table", "candidate join keys"),
        allowed_repair_scopes=("join_key_binding", "join_cardinality", "schema_alignment"),
    ),
    SkillSpec(
        id="groupby_pivot_grain",
        title="Groupby and pivot grain controller",
        modality="csv",
        families=("aggregation", "groupby", "pivot"),
        trigger_terms=("group", "aggregate", "average", "mean", "sum", "count", "pivot", "wide"),
        purpose="Keep aggregate grain, named aggregations, and pivot orientation explicit.",
        workflow_hooks=(
            "bind output grain before coding",
            "use named aggregations with public output names",
            "preserve non-pivot aggregate metrics unless public text drops them",
        ),
        required_public_evidence=("group keys", "aggregation functions", "output schema"),
        allowed_repair_scopes=("aggregation_block", "pivot_block", "final_projection"),
    ),
    SkillSpec(
        id="sort_topk_order",
        title="Sort/top-k ordering controller",
        modality="csv",
        families=("sort", "topk"),
        trigger_terms=("sort", "top", "highest", "lowest", "ascending", "descending", "rank"),
        purpose="Bind sort keys, directions, tie policy, and limit timing from public text.",
        workflow_hooks=(
            "sort after value-producing operations",
            "apply limit only after the requested sort",
            "use stable sort and no hidden secondary keys unless public text names them",
        ),
        required_public_evidence=("output schema",),
        allowed_repair_scopes=("sort_direction", "sort_key_binding", "limit_timing"),
    ),
    SkillSpec(
        id="numeric_formula_scale",
        title="Numeric formula and rounding controller",
        modality="csv",
        families=("numeric_transform", "rounding"),
        trigger_terms=("round", "decimal", "z-score", "z score", "normalize", "standardize", "percent", "percentage"),
        purpose="Bind numeric convention, scale, ddof, rounding timing, and null handling.",
        workflow_hooks=(
            "record ddof/scale/percent convention",
            "round at the public requested stage",
            "recompute one public sample row when possible",
        ),
        required_public_evidence=("output schema",),
        allowed_repair_scopes=("numeric_formula_block", "rounding"),
    ),
    SkillSpec(
        id="workbook_target_binder",
        title="Workbook target range binder",
        modality="xlsx",
        families=("target_range", "workbook_hygiene", "style"),
        trigger_terms=("workbook", "worksheet", "sheet", "cell", "range", "target", "answer"),
        purpose="Bind workbook target sheet/range/route and preserve non-target regions.",
        workflow_hooks=(
            "inspect sheet names, used ranges, formulas, and sheet-role-isolated structural templates",
            "choose value/formula/style/range route from public evidence",
            "write only output.xlsx and only mutate public target regions",
        ),
        required_public_evidence=("target range",),
        allowed_repair_scopes=("target_range", "styles", "formula_cells"),
    ),
    SkillSpec(
        id="workbook_formula_recalc",
        title="Workbook formula and recalculation controller",
        modality="xlsx",
        families=("formula", "recalc"),
        trigger_terms=("formula", "formulas", "recalc", "xlookup", "ifna", "filter", "unique", "aggregate"),
        purpose="Avoid unsupported Excel formulas and bind formula/value route explicitly.",
        workflow_hooks=(
            "prefer computed values unless formulas are required",
            "avoid _xlfn/_xludf-prone functions unless public template already uses them",
            "derive relative references from nearby public formulas",
        ),
        required_public_evidence=("target range",),
        allowed_repair_scopes=("formula_cells", "target_range"),
    ),
    SkillSpec(
        id="artifact_finalizer_hygiene",
        title="Artifact finalizer hygiene",
        modality="any",
        families=("output_path", "schema_projection", "workbook_hygiene"),
        trigger_terms=("output", "gt.csv", "output.xlsx", "save", "write", "artifact"),
        purpose="Make the final artifact boring, correctly named, and free of helper leakage.",
        workflow_hooks=(
            "CSV tasks write exactly gt.csv",
            "workbook tasks write exactly output.xlsx",
            "hash and record artifacts after finalization",
        ),
        allowed_repair_scopes=("output_path", "final_projection", "helper_column_removal", "target_range"),
    ),
)


def match_skills(
    *,
    task_objective: str,
    modality: str | None,
    public_evidence: set[str] | None = None,
    failure_families: Iterable[str] = (),
    max_matches: int = 6,
) -> list[SkillMatch]:
    evidence = expand_public_evidence(public_evidence or set())
    family_set = {_normalize(item) for item in failure_families}
    matches: list[SkillMatch] = []
    for skill in CORE_SKILLS:
        if modality and skill.modality not in {"any", modality}:
            continue
        matched_terms = tuple(term for term in skill.trigger_terms if _contains_term(task_objective, term))
        matched_families = tuple(
            family for family in skill.families if _normalize(family) in family_set
        )
        if family_set and not matched_families:
            continue
        if not matched_terms and not matched_families:
            continue
        denied = tuple(term for term in skill.deny_terms if _contains_term(task_objective, term))
        missing = missing_public_evidence(skill.required_public_evidence, evidence)
        score = (len(matched_terms) + 1.5 * len(matched_families)) / max(
            len(skill.trigger_terms) + len(skill.families),
            1,
        )
        matches.append(
            SkillMatch(
                skill=skill,
                score=score,
                matched_terms=matched_terms + matched_families,
                missing_evidence=missing,
                denied_by_terms=denied,
            )
        )
    return sorted(matches, key=lambda item: (-item.eligible, -item.score, item.skill.id))[:max_matches]


def build_skill_context(
    *,
    task_objective: str,
    modality: str | None,
    public_evidence: set[str] | None = None,
    failure_families: Iterable[str] = (),
    max_matches: int = 6,
) -> dict[str, Any]:
    matches = match_skills(
        task_objective=task_objective,
        modality=modality,
        public_evidence=public_evidence or set(),
        failure_families=failure_families,
        max_matches=max_matches,
    )
    eligible = [match for match in matches if match.eligible]
    return {
        "schema_version": "dataflow.sdk_skill_context.v1",
        "modality": modality or "",
        "selected_skills": [match.to_prompt_item() for match in matches],
        "workflow_hooks": _dedupe(
            hook for match in eligible for hook in match.skill.workflow_hooks
        ),
        "allowed_repair_scopes": _dedupe(
            scope for match in eligible for scope in match.skill.allowed_repair_scopes
        ),
        "runtime_policy": [
            "skills are reusable methods, not benchmark or task-id switches",
            "skills may route inspection and repair only when public evidence gates pass",
            "irreducibly sparse experience stays in lessons, not in the core skill list",
        ],
    }


def skill_registry_manifest() -> dict[str, Any]:
    return {
        "schema_version": "dataflow.sdk_skill_registry.v1",
        "skill_count": len(CORE_SKILLS),
        "skills": [skill.to_dict() for skill in CORE_SKILLS],
    }


def write_skill_registry_manifest(path: str | Path) -> None:
    Path(path).write_text(
        json.dumps(skill_registry_manifest(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _contains_term(text: str, term: str) -> bool:
    normalized = text.lower()
    normalized_term = term.lower().strip()
    if not normalized_term:
        return False
    if re.search(r"[^a-z0-9_ ]", normalized_term):
        return normalized_term in normalized
    if " " in normalized_term:
        return normalized_term in normalized
    return re.search(rf"\b{re.escape(normalized_term)}\b", normalized) is not None


def _normalize(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text).lower()).strip()


def _dedupe(items: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        text = str(item).strip()
        if not text or text in seen:
            continue
        seen.add(text)
        result.append(text)
    return result
