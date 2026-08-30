"""Evidence-based intent classification for public processing instructions.

The deterministic layer deliberately recognises a small operation ontology,
not a catalogue of benchmark sentences.  It extracts action/object relations
from directive clauses, records negative and hypothetical clauses separately,
and leaves novel language unresolved for the model plan to ground with an
exact quote from the public instruction.
"""

from __future__ import annotations

import re
from typing import Any, Iterable


WORKBOOK_CAPABILITIES = (
    "formula_completion",
    "formatting",
    "row_reorder",
    "visualization",
    "new_sheet",
    "debugging",
    "general_mutation",
)

_CAPABILITY_ALIASES = {
    "formula": "formula_completion",
    "formulas": "formula_completion",
    "calculation": "formula_completion",
    "calculate": "formula_completion",
    "derive": "formula_completion",
    "cell_value": "general_mutation",
    "cell_values": "general_mutation",
    "values": "general_mutation",
    "style": "formatting",
    "styles": "formatting",
    "format": "formatting",
    "sort": "row_reorder",
    "reorder_rows": "row_reorder",
    "sheet": "new_sheet",
    "sheet_structure": "new_sheet",
    "worksheet": "new_sheet",
    "chart": "visualization",
    "charts": "visualization",
    "visualize": "visualization",
    "repair": "debugging",
    "workbook_edit": "general_mutation",
}

_CREATE_ACTION = re.compile(
    r"\b(?:create|add|insert|make|build|generate|produce|materiali[sz]e|"
    r"render|place|put|write|copy|move|export|output|display|show|present|"
    r"spin\s+up|set\s+up)\b",
    re.IGNORECASE,
)
_SHEET_OBJECT = re.compile(r"\b(?:work\s*sheet|sheet|tab)\b", re.IGNORECASE)
_NEW_MODIFIER = re.compile(
    r"\b(?:new|fresh|separate|another|own|dedicated|standalone)\b",
    re.IGNORECASE,
)
_VISUAL_ACTION = re.compile(
    r"\b(?:create|add|insert|build|generate|draw|plot|render|visuali[sz]e|"
    r"illustrate|display|show|present)\b",
    re.IGNORECASE,
)
_VISUAL_OBJECT = re.compile(
    r"\b(?:chart|graph|plot|sparkline|dashboard|visuali[sz]ation)\b",
    re.IGNORECASE,
)
_ROW_ORDER_ACTION = re.compile(
    r"\b(?:sort(?:ed|ing)?|order(?:ed|ing)?|arrang(?:e|ed|ing)|rank(?:ed|ing)?|reorder(?:ed|ing)?)\b",
    re.IGNORECASE,
)
_ROW_ORDER_OBJECT = re.compile(
    r"\b(?:data|rows?|records?|table|entries|dataset)\b|"
    r"\b(?:ascending|descending|alphabetical|chronological|a\s+to\s+z|z\s+to\s+a)\b",
    re.IGNORECASE,
)
_STYLE_ACTION = re.compile(
    r"\b(?:format|style|highlight|emphasi[sz]e|mark|decorate|apply|set|"
    r"change|correct|give|make|display|show|stand\s+out)\b",
    re.IGNORECASE,
)
_STYLE_OBJECT = re.compile(
    r"\b(?:fill|background|font|typeface|bold|italic|underline|border|"
    r"alignment|number\s+format|currency\s+format|accounting\s+format|"
    r"currency|accounting|percentage(?:\s+format)?|percent(?:\s+format)?|"
    r"colour|color|red|green|blue|yellow|white)\b",
    re.IGNORECASE,
)
_FORMULA_ACTION = re.compile(
    r"\b(?:calculate|compute|derive|forecast|project|recalculate|populate|write|enter|"
    r"evaluate|total|sum|subtract|multiply|divide|link|complete)\b",
    re.IGNORECASE,
)
_FORMULA_OBJECT = re.compile(
    r"\b(?:formulas?|calculations?|results?|totals?|subtotals?|difference|ratio|"
    r"percentage|margin|rate|amount|values?|cells?|columns?|ranges?)\b|"
    r"(?<!\w)[A-Z]{1,3}[1-9][0-9]*\s*[+\-*/]\s*[A-Z]{1,3}[1-9][0-9]*(?!\w)|"
    r"\b\w[\w ]{0,40}\s*=\s*\w[\w ]{0,40}\s*[+\-*/]\s*\w",
    re.IGNORECASE,
)
_DEBUG_ACTION = re.compile(
    r"\b(?:debug|audit|repair|fix|correct|troubleshoot|diagnose)\b",
    re.IGNORECASE,
)
_DEBUG_OBJECT = re.compile(
    r"\b(?:error|errors|broken|wrong|incorrect|inconsistent|formula|"
    r"calculation|workbook|sheet|cells?)\b",
    re.IGNORECASE,
)
_MUTATION_ACTION = re.compile(
    r"\b(?:write|enter|populate|replace|update|change|fill|clear|delete|"
    r"remove|rename|convert|transform)\b",
    re.IGNORECASE,
)
_MUTATION_OBJECT = re.compile(
    r"\b(?:values?|cells?|ranges?|rows?|columns?|headers?|labels?|workbook|"
    r"worksheet|sheet|table|data)\b",
    re.IGNORECASE,
)

_NEGATIVE = re.compile(
    r"\b(?:do\s+not|don't|must\s+not|should\s+not|never|avoid|"
    r"without\s+(?=(?:changing|altering|modifying|creating|adding|inserting|"
    r"deleting|removing|overwriting|using|writing|sorting|reordering|"
    r"formulas?|charts?|formatting)\b))",
    re.IGNORECASE,
)
_PRESERVE_ONLY = re.compile(
    r"\b(?:keep|leave|preserve|retain)\b.{0,160}\b(?:unchanged|intact|"
    r"as[- ]is|unmodified|untouched)\b",
    re.IGNORECASE,
)
_CONDITIONAL_PREFIX = re.compile(
    r"^\s*(?:if|unless|whether|assuming|provided\s+that)\b",
    re.IGNORECASE,
)

_MODEL_EVIDENCE_ANCHORS = {
    "new_sheet": re.compile(
        r"\b(?:work\s*sheet|sheet|tab)\b",
        re.IGNORECASE,
    ),
    "visualization": re.compile(
        r"\b(?:chart|graph|plot|sparkline|dashboard|visual)\w*\b",
        re.IGNORECASE,
    ),
    "row_reorder": re.compile(
        r"\b(?:sort|order|arrange|rank|ascending|descending|alphabetical|"
        r"chronological|reorder)\w*\b",
        re.IGNORECASE,
    ),
    "formatting": re.compile(
        r"\b(?:format|style|highlight|fill|background|font|typeface|bold|"
        r"italic|underline|border|alignment|colou?r)\w*\b",
        re.IGNORECASE,
    ),
    "formula_completion": re.compile(
        r"\b(?:formula|calculate|compute|derive|forecast|project|recalculate|"
        r"total|sum|subtract|multiply|divide|ratio|margin|percentage)\w*\b|"
        r"(?<!\w)[A-Z]{1,3}[1-9][0-9]*\s*[+\-*/]",
        re.IGNORECASE,
    ),
    "debugging": re.compile(
        r"\b(?:debug|audit|repair|fix|correct|troubleshoot|diagnose|error|"
        r"broken|wrong|incorrect)\w*\b",
        re.IGNORECASE,
    ),
}


def canonical_capability(value: Any) -> str:
    normalized = re.sub(r"[\s\-]+", "_", str(value or "").strip().casefold())
    normalized = _CAPABILITY_ALIASES.get(normalized, normalized)
    return normalized if normalized in WORKBOOK_CAPABILITIES else ""


def public_directive_clauses(text: str) -> tuple[list[str], list[dict[str, str]]]:
    """Return active directive clauses and separately recorded constraints."""

    directives: list[str] = []
    constraints: list[dict[str, str]] = []
    raw_segments = re.split(
        r"(?:[.!?;]+(?=\s+|$)|\r?\n+|\s+\bbut\b\s+)",
        str(text or ""),
        flags=re.IGNORECASE,
    )
    for raw in raw_segments:
        clause = raw.strip(" \t,:-")
        if not clause:
            continue

        # A conditional antecedent describes a possible state, not a requested
        # mutation.  Its consequence remains a directive when one is present.
        if _CONDITIONAL_PREFIX.match(clause):
            antecedent, separator, consequence = clause.partition(",")
            constraints.append({"kind": "conditional", "text": antecedent.strip()})
            if not separator or not consequence.strip():
                continue
            clause = re.sub(r"^\s*(?:then\s+)?", "", consequence).strip()

        negative = _NEGATIVE.search(clause)
        if negative:
            # A leading negative adjunct can be followed by a real directive:
            # ``Without changing formulas, format the cells as currency``.
            # Keep the two grammatical scopes separate instead of discarding
            # the directive or authorising the negated operation.
            comma = clause.find(",", negative.end())
            if negative.start() == 0 and comma >= 0:
                constraints.append(
                    {"kind": "negative", "text": clause[:comma].strip()}
                )
                clause = clause[comma + 1 :].strip()
            else:
                positive_prefix = clause[: negative.start()].strip(" ,")
                constraints.append(
                    {
                        "kind": "negative",
                        "text": clause[negative.start() :].strip(),
                    }
                )
                clause = positive_prefix

        preserve = _PRESERVE_ONLY.search(clause)
        if preserve:
            before = clause[: preserve.start()].strip(" ,")
            after = clause[preserve.end() :].strip(" ,")
            constraints.append({"kind": "preservation", "text": preserve.group(0).strip()})
            clause = " ".join(part for part in (before, after) if part)

        clause = clause.strip()
        if clause:
            directives.append(clause)
    return directives, constraints


def public_directive_text(text: str) -> str:
    directives, _constraints = public_directive_clauses(text)
    return ". ".join(directives)


def extract_workbook_intent(
    instruction: str,
    *,
    declared_capabilities: Iterable[Any] = (),
) -> dict[str, Any]:
    """Extract composable workbook capabilities with public evidence."""

    clauses, constraints = public_directive_clauses(instruction)
    evidence: list[dict[str, Any]] = []
    for clause_index, clause in enumerate(clauses):
        new_sheet_relation = _new_sheet_relation(clause)
        if new_sheet_relation is not None:
            action, obj, modifier = new_sheet_relation
            evidence.append(
                {
                    "capability": "new_sheet",
                    "status": "requested",
                    "confidence": "high",
                    "source": "public_action_object_relation",
                    "clause": clause,
                    "clause_index": clause_index,
                    "position": min(
                        action.start(),
                        obj.start(),
                        modifier.start() if modifier else len(clause),
                    ),
                }
            )
        relations = (
            ("visualization", _VISUAL_ACTION, _VISUAL_OBJECT, None),
            ("row_reorder", _ROW_ORDER_ACTION, _ROW_ORDER_OBJECT, None),
            ("formatting", _STYLE_ACTION, _STYLE_OBJECT, None),
            ("formula_completion", _FORMULA_ACTION, _FORMULA_OBJECT, None),
            ("debugging", _DEBUG_ACTION, _DEBUG_OBJECT, None),
            ("general_mutation", _MUTATION_ACTION, _MUTATION_OBJECT, None),
        )
        for capability, action_pattern, object_pattern, modifier_pattern in relations:
            relation = _action_object_relation(
                clause,
                action_pattern=action_pattern,
                object_pattern=object_pattern,
                modifier_pattern=modifier_pattern,
            )
            if relation is None:
                continue
            action, obj, modifier = relation
            evidence.append(
                {
                    "capability": capability,
                    "status": "requested",
                    "confidence": "high",
                    "source": "public_action_object_relation",
                    "clause": clause,
                    "clause_index": clause_index,
                    "position": min(action.start(), obj.start(), modifier.start() if modifier else len(clause)),
                }
            )

    for value in declared_capabilities:
        capability = canonical_capability(value)
        if not capability:
            continue
        evidence.append(
            {
                "capability": capability,
                "status": "requested",
                "confidence": "high",
                "source": "explicit_public_task_contract",
                "clause": "",
                "clause_index": -1,
                "position": -1,
            }
        )

    ordered_evidence = sorted(
        evidence,
        key=lambda item: (
            int(item.get("clause_index", 0)),
            int(item.get("position", 0)),
            WORKBOOK_CAPABILITIES.index(str(item["capability"])),
        ),
    )
    requested = list(
        dict.fromkeys(str(item["capability"]) for item in ordered_evidence)
    )
    if any(item not in {"general_mutation", "debugging"} for item in requested):
        requested = [item for item in requested if item != "general_mutation"]
    concrete = [
        item
        for item in requested
        if item not in {"debugging", "general_mutation"}
    ]
    primary = concrete[0] if concrete else (requested[0] if requested else "general_mutation")
    if primary in requested:
        requested = [primary, *(item for item in requested if item != primary)]
    elif not requested:
        requested = [primary]
    return {
        "primary": primary,
        "capabilities": requested,
        "evidence": ordered_evidence,
        "constraints": constraints,
        "status": "resolved" if ordered_evidence else "ambiguous",
    }


def _new_sheet_relation(
    clause: str,
) -> tuple[re.Match[str], re.Match[str], re.Match[str] | None] | None:
    """Recognise sheet creation without confusing an existing destination.

    ``Create a summary tab`` makes the sheet object the thing being created,
    while ``add a column on the Sales sheet`` merely names a destination.
    The distinction is grammatical and does not depend on sheet names or a
    catalogue of benchmark sentences.
    """

    actions = list(_CREATE_ACTION.finditer(clause))
    objects = list(_SHEET_OBJECT.finditer(clause))
    modifiers = list(_NEW_MODIFIER.finditer(clause))
    destination_preposition = re.compile(
        r"\b(?:in|on|within|from|to|into|onto|under|over|inside|using)\b",
        re.IGNORECASE,
    )
    for action in actions:
        for obj in objects:
            modifier = next(
                (
                    item
                    for item in modifiers
                    if (
                        item.end() <= obj.start()
                        and obj.start() - item.end() <= 32
                    )
                    or (
                        obj.end() <= item.start() <= obj.end() + 24
                        and re.search(
                            r"\bof\s+(?:its|their|your)\s+$",
                            clause[obj.end() : item.start()],
                            re.IGNORECASE,
                        )
                        is not None
                    )
                ),
                None,
            )
            forward_gap = obj.start() - action.end()
            if 0 <= forward_gap <= 160:
                gap = clause[action.end() : obj.start()]
                if modifier is not None or destination_preposition.search(gap) is None:
                    return action, obj, modifier
            reverse_gap = action.start() - obj.end()
            if 0 <= reverse_gap <= 100:
                bridge = clause[obj.end() : action.start()]
                passive = re.search(
                    r"\b(?:be|been|being|should|must|need(?:s|ed)?\s+to)\b",
                    bridge,
                    re.IGNORECASE,
                )
                if passive is not None or modifier is not None:
                    return action, obj, modifier
    return None


def _action_object_relation(
    clause: str,
    *,
    action_pattern: re.Pattern[str],
    object_pattern: re.Pattern[str],
    modifier_pattern: re.Pattern[str] | None,
) -> tuple[re.Match[str], re.Match[str], re.Match[str] | None] | None:
    """Find one bounded grammatical relation rather than global word co-occurrence."""

    actions = list(action_pattern.finditer(clause))
    objects = list(object_pattern.finditer(clause))
    modifiers = list(modifier_pattern.finditer(clause)) if modifier_pattern else []
    for action in actions:
        for obj in objects:
            modifier: re.Match[str] | None = None
            if modifier_pattern is not None:
                modifier = next(
                    (
                        item
                        for item in modifiers
                        if (
                            item.end() <= obj.start()
                            and obj.start() - item.end() <= 32
                        )
                        or (
                            obj.end() <= item.start() <= obj.end() + 24
                            and re.search(
                                r"\bof\s+(?:its|their|your)\s+$",
                                clause[obj.end() : item.start()],
                                re.IGNORECASE,
                            )
                            is not None
                        )
                    ),
                    None,
                )
                if modifier is None:
                    continue
            forward_gap = obj.start() - action.end()
            reverse_gap = action.start() - obj.end()
            forward = 0 <= forward_gap <= 160
            passive = (
                0 <= reverse_gap <= 100
                and re.search(
                    r"\b(?:be|been|being|should|must|need(?:s|ed)?\s+to)\b",
                    clause[obj.end() : action.start()],
                    re.IGNORECASE,
                )
                is not None
            )
            fronted_destination = (
                modifier is not None and 0 <= reverse_gap <= 160
            )
            if not (forward or passive or fronted_destination):
                continue
            return action, obj, modifier
    return None


def grounded_model_capabilities(
    *,
    instruction: str,
    task_contract: dict[str, Any] | None,
    operation_plan: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    """Validate model capability claims against exact public-text evidence.

    The model is the semantic fallback for novel language, but a claim grants
    no capability unless it cites a non-trivial excerpt that occurs in the
    public instruction.  This prevents a hallucinated plan from authorising
    itself.
    """

    # Model evidence must come from an active directive, not merely occur in
    # a negated, hypothetical, or preservation-only part of the instruction.
    public_text = _normalized_quote(public_directive_text(instruction))
    accepted: list[dict[str, str]] = []
    rejected: list[dict[str, str]] = []
    contract = task_contract if isinstance(task_contract, dict) else {}
    contract_claims = contract.get("mutation_capabilities") or []
    if isinstance(contract_claims, str):
        contract_claims = [contract_claims]
    contract_evidence = contract.get("public_evidence") or {}
    for value in contract_claims:
        capability = canonical_capability(value)
        quote = _claim_quote(contract_evidence, capability)
        _record_grounded_claim(
            accepted,
            rejected,
            public_text=public_text,
            capability=capability,
            quote=quote,
            source="model_task_contract",
        )

    operation_mapping = {
        "derive": "formula_completion",
        "format": "formatting",
        "reorder_rows": "row_reorder",
        "sort": "row_reorder",
        "new_sheet": "new_sheet",
        "visualization": "visualization",
        "chart": "visualization",
    }
    for index, item in enumerate(operation_plan or []):
        if not isinstance(item, dict):
            continue
        claims = item.get("mutation_capabilities") or item.get("capability") or []
        if isinstance(claims, str):
            claims = [claims]
        operation = re.sub(r"[\s\-]+", "_", str(item.get("operation") or "").casefold())
        if operation in operation_mapping:
            claims = [*claims, operation_mapping[operation]]
        quote_value = item.get("public_evidence") or ""
        for value in claims:
            capability = canonical_capability(value)
            quote = _claim_quote(quote_value, capability)
            _record_grounded_claim(
                accepted,
                rejected,
                public_text=public_text,
                capability=capability,
                quote=quote,
                source=f"model_operation_plan[{index}]",
            )
    return {
        "schema_version": "dataflow.sdk_grounded_operation_intent.v1",
        "accepted_capabilities": list(
            dict.fromkeys(item["capability"] for item in accepted)
        ),
        "accepted_evidence": accepted,
        "rejected_claims": rejected,
        "policy": (
            "model intent may resolve novel language only with an exact public "
            "instruction excerpt; transaction validation still checks the actual diff"
        ),
    }


def _claim_quote(value: Any, capability: str) -> str:
    if isinstance(value, dict):
        candidate = value.get(capability)
        if candidate is None:
            candidate = value.get(_reverse_alias(capability))
        return str(candidate or "")
    if isinstance(value, list):
        return " ".join(str(item) for item in value if str(item).strip())
    return str(value or "")


def _reverse_alias(capability: str) -> str:
    return {
        "formula_completion": "formula",
        "row_reorder": "sort",
        "new_sheet": "sheet_structure",
        "visualization": "chart",
    }.get(capability, capability)


def _record_grounded_claim(
    accepted: list[dict[str, str]],
    rejected: list[dict[str, str]],
    *,
    public_text: str,
    capability: str,
    quote: str,
    source: str,
) -> None:
    normalized = _normalized_quote(quote)
    record = {"capability": capability, "public_evidence": quote, "source": source}
    if not capability:
        record["reason"] = "unknown_capability"
        rejected.append(record)
    elif len(normalized) < 8:
        record["reason"] = "public_evidence_too_short"
        rejected.append(record)
    elif normalized not in public_text:
        record["reason"] = "public_evidence_not_found_in_instruction"
        rejected.append(record)
    elif (
        capability in _MODEL_EVIDENCE_ANCHORS
        and not _contains_non_ascii_letter(quote)
        and _MODEL_EVIDENCE_ANCHORS[capability].search(quote) is None
    ):
        record["reason"] = "public_evidence_lacks_capability_object"
        rejected.append(record)
    else:
        accepted.append(record)


def _normalized_quote(value: Any) -> str:
    return re.sub(
        r"\s+",
        " ",
        str(value or "").strip(" \t\r\n.,;:!?\"'").casefold(),
    )


def _contains_non_ascii_letter(value: str) -> bool:
    return any(character.isalpha() and ord(character) > 127 for character in value)
