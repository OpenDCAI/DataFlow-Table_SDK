"""
Correctness Refiner — targeted offline correctness improvement.

When a script runs successfully (returncode=0) but produces semantically wrong output,
this module analyzes what went wrong and generates a targeted refinement prompt.

Cleanly separated from the runtime repair loop:
  - Repair loop:    runtime failures (stderr, missing output, crash)
  - Correctness refiner: semantic failures (wrong values, wrong structure, wrong grain)

Uses only public information — no gold data, no expected values, no evaluator diffs.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pandas as pd


SCHEMA_VERSION = "dataflow.correctness_refiner.v1"


@dataclass
class RuleCheck:
    """Check result for one processing rule."""
    rule_index: int
    rule_text: str = ""
    status: str = "unknown"  # ok | likely_wrong | cannot_verify
    evidence: str = ""
    repair_scope: str = ""


@dataclass
class RefinementPlan:
    """Structured refinement plan for a failed script."""
    task_objective: str = ""
    rules: list[RuleCheck] = field(default_factory=list)
    structural_issues: list[str] = field(default_factory=list)
    semantic_issues: list[dict[str, Any]] = field(default_factory=list)
    repair_scopes: list[str] = field(default_factory=list)
    refinement_prompt: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "rule_count": len(self.rules),
            "suspicious_rules": [
                {"index": r.rule_index, "text": r.rule_text[:200], "status": r.status, "repair_scope": r.repair_scope}
                for r in self.rules if r.status == "likely_wrong"
            ],
            "structural_issues": self.structural_issues,
            "semantic_issues": self.semantic_issues[:5],
            "repair_scopes": self.repair_scopes,
            "refinement_prompt": self.refinement_prompt,
        }


# ─── Rule Decomposition ────────────────────────────────────────────────────

def decompose_rules(task_objective: str) -> list[RuleCheck]:
    """Extract individual processing rules from task text."""
    rules: list[RuleCheck] = []

    # Match rule delimiters: "Rule 1:", "Rule N:", "1.", "2)"
    # Handle both line-start and inline (e.g., "Rule 1: ... Rule 2: ...")
    rule_splitter = re.compile(
        r'(?:^|\s)(?:Rule\s*)?(\d+)\s*[:.)-]\s*',
        re.MULTILINE | re.IGNORECASE,
    )

    # Split by rule boundaries found in the text
    parts = rule_splitter.split(task_objective)
    # parts alternates: [prefix, rule_num_1, rule_text_1, rule_num_2, rule_text_2, ...]
    for i in range(1, len(parts), 2):
        try:
            rule_idx = int(parts[i])
            rule_text = parts[i + 1].strip() if i + 1 < len(parts) else ""
            if rule_text:
                rules.append(RuleCheck(
                    rule_index=rule_idx,
                    rule_text=rule_text,
                ))
        except (ValueError, IndexError):
            pass

    return rules


# ─── Output Structure Analysis ──────────────────────────────────────────────

def _classify_rule_type(rule_text: str) -> str:
    """Classify what kind of operation a rule performs."""
    r = rule_text.lower()
    if any(w in r for w in ('merge', 'join', 'combine')):
        return 'join'
    if any(w in r for w in ('group', 'aggregate', 'calculate the')):
        return 'groupby'
    if 'pivot' in r:
        return 'pivot'
    if any(w in r for w in ('sort', 'order', 'ascending', 'descending', 'top', 'largest', 'smallest')):
        return 'sort'
    if any(w in r for w in ('filter', 'keep only', 'select where', 'remove rows')):
        return 'filter'
    if any(w in r for w in ('split', 'delete', 'drop', 'remove column', 'keep column')):
        return 'schema'
    if any(w in r for w in ('add column', 'create column', 'new column', 'fill', 'when', 'if', 'condition')):
        return 'conditional'
    if any(w in r for w in ('calculate', 'compute', 'ratio', 'percentage', 'normalize', 'standardize')):
        return 'numeric'
    return 'transform'


def _check_rule_against_output(
    rule: RuleCheck,
    script_text: str,
    output_df: pd.DataFrame | None,
) -> RuleCheck:
    """Check one rule against output structure (no gold data)."""
    rt = _classify_rule_type(rule.rule_text)

    if output_df is None:
        rule.status = "cannot_verify"
        rule.evidence = "no output DataFrame"
        return rule

    cols_lower = [str(c).lower() for c in output_df.columns]

    if rt == 'join':
        # Check: does the output have columns that look like they came from multiple inputs?
        # Check: _x/_y suffixes indicate unresolved merge
        suffixed = [c for c in output_df.columns if str(c).endswith('_x') or str(c).endswith('_y')]
        if suffixed:
            rule.status = "likely_wrong"
            rule.evidence = f"Unresolved merge suffixed columns: {suffixed}"
            rule.repair_scope = "merge_column_resolution"
        else:
            rule.status = "ok"

    elif rt == 'groupby':
        # Check: output row count is reasonable for a grouped result
        # (can't verify exact grain without gold, but can flag extremes)
        if len(output_df) == 0:
            rule.status = "likely_wrong"
            rule.evidence = "groupby produced empty output"
            rule.repair_scope = "groupby_pivot_grain"
        elif len(output_df) == 1 and 'count' in rule.rule_text.lower():
            rule.status = "cannot_verify"
            rule.evidence = "single-row groupby result — may be correct or may have over-aggregated"
        else:
            rule.status = "ok"

    elif rt == 'pivot':
        # Check: pivot columns exist and don't look wrong
        pivot_cols_in_rule = re.findall(r'(\w+)\s*(?:column|field|metric|value)', rule.rule_text, re.IGNORECASE)
        for pc in pivot_cols_in_rule:
            found = any(pc.lower() in c for c in cols_lower)
            if not found:
                rule.status = "likely_wrong"
                rule.evidence = f"Pivot column '{pc}' mentioned in rule not found in output columns"
                rule.repair_scope = "pivot_block"
                break
        if rule.status == "unknown":
            rule.status = "ok"

    elif rt == 'sort':
        # Check: any monotonic sort in output?
        numeric_cols = output_df.select_dtypes(include=['number']).columns[:5]
        is_sorted = False
        for col in numeric_cols:
            vals = output_df[col].dropna()
            if len(vals) > 1:
                diffs = vals.diff().dropna()
                if (diffs >= 0).all() or (diffs <= 0).all():
                    is_sorted = True
                    break
        if not is_sorted and len(output_df) > 1:
            rule.status = "likely_wrong"
            rule.evidence = f"No monotonic sort detected in output numeric columns"
            rule.repair_scope = "sort_order"
        else:
            rule.status = "ok"

    elif rt == 'conditional':
        # Check: output has more columns than inputs (new column was added)
        # Can't verify values, but can check structure
        rule.status = "ok"  # Structural check insufficient — value-level test needed

    elif rt == 'numeric':
        # Check: output numeric columns have reasonable ranges
        for col in output_df.select_dtypes(include=['number']).columns[:10]:
            vals = output_df[col].dropna()
            if len(vals) > 0:
                if vals.min() < 0 and 'count' in col.lower():
                    rule.status = "likely_wrong"
                    rule.evidence = f"Count column '{col}' has negative values"
                    rule.repair_scope = "numeric_formula_block"
                    break
        if rule.status == "unknown":
            rule.status = "ok"

    else:
        rule.status = "ok"

    return rule


# ─── Refinement Plan Builder ────────────────────────────────────────────────

def build_refinement_plan(
    *,
    task_objective: str,
    script_text: str,
    output_df: pd.DataFrame | None,
    semantic_risk_report: dict[str, Any] | None = None,
    prepass_facts: dict[str, Any] | None = None,
) -> RefinementPlan:
    """Build a structured refinement plan for a script that ran but produced wrong output.

    Returns a RefinementPlan with targeted repair scopes and a refinement prompt
    that can be injected into the orchestrator for a focused re-generation.
    """
    plan = RefinementPlan(task_objective=task_objective)

    # 1. Decompose rules
    rules = decompose_rules(task_objective)
    plan.rules = rules

    # 2. Check each rule against output structure
    for i, rule in enumerate(rules):
        rules[i] = _check_rule_against_output(rule, script_text, output_df)

    plan.rules = rules

    # 3. Collect structural issues
    suspicious = [r for r in rules if r.status == "likely_wrong"]
    uncategorized = [r for r in rules if r.status == "cannot_verify"]

    plan.structural_issues = [
        f"Rule {r.rule_index} ({_classify_rule_type(r.rule_text)}): {r.evidence}"
        for r in suspicious
    ]

    # 4. Collect semantic issues
    if semantic_risk_report:
        blocking = semantic_risk_report.get("blocking_issues") or []
        advisory = semantic_risk_report.get("advisory_public_failures") or []
        all_issues = list(blocking) + list(advisory)
        plan.semantic_issues = [
            {"code": iss.get("code", ""), "message": str(iss.get("message", ""))[:200]}
            for iss in all_issues
        ]

    # 5. Determine repair scopes
    scopes = set()
    for r in suspicious:
        if r.repair_scope:
            scopes.add(r.repair_scope)
    for iss in plan.semantic_issues:
        code = iss.get("code", "")
        # Map common codes to scopes
        if "pivot" in code:
            scopes.add("pivot_block")
        if "join" in code or "merge" in code:
            scopes.add("join_key_binding")
        if "sort" in code or "order" in code:
            scopes.add("sort_order")
        if "null" in code:
            scopes.add("null_handling")
    if not scopes:
        scopes.add("general_correctness")
    plan.repair_scopes = sorted(scopes)

    # 6. Generate refinement prompt
    plan.refinement_prompt = _build_refinement_prompt(suspicious, uncategorized, plan)

    return plan


def _build_refinement_prompt(
    suspicious: list[RuleCheck],
    uncategorized: list[RuleCheck],
    plan: RefinementPlan,
) -> str:
    """Generate a targeted refinement prompt fragment."""
    parts: list[str] = []

    parts.append("CORRECTNESS REFINEMENT: The previous script ran without errors but produced incorrect output.")
    parts.append("")

    if suspicious:
        parts.append("Likely problematic rules:")
        for r in suspicious:
            parts.append(f"  Rule {r.rule_index} ({_classify_rule_type(r.rule_text)}): {r.evidence}")
        parts.append("")

    if uncategorized:
        parts.append("Rules that could not be verified structurally:")
        for r in uncategorized:
            parts.append(f"  Rule {r.rule_index}: {r.rule_text[:150]}...")
        parts.append("")

    parts.append(f"Repair scopes: {', '.join(plan.repair_scopes)}")

    if plan.semantic_issues:
        parts.append("")
        parts.append("Semantic risk issues from previous attempt:")
        for iss in plan.semantic_issues[:5]:
            parts.append(f"  - {iss.get('code', '?')}: {iss.get('message', '')[:150]}")

    parts.append("")
    parts.append("REFINEMENT INSTRUCTIONS:")
    parts.append("1. Re-read each problematic rule and verify the script implements it correctly.")
    parts.append("2. Check: join keys correct? aggregation function right? condition order correct? null values handled?")
    parts.append("3. Fix ONLY the rules listed above. Preserve all other logic.")
    parts.append("4. After fixing, add an assertion that verifies the fix: print the key intermediate result.")

    return "\n".join(parts)


# ─── Output Loading ─────────────────────────────────────────────────────────

def load_output_df(processed_files: list[str]) -> pd.DataFrame | None:
    """Load output CSV for structural analysis."""
    for pf in processed_files:
        pf_path = Path(pf)
        if pf_path.suffix.lower() == '.csv' and pf_path.exists():
            try:
                return pd.read_csv(pf_path, nrows=50)  # Only need structure
            except Exception:
                pass
    return None
