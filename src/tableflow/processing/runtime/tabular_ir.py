"""Typed intermediate representation for public table-processing tasks.

The IR is intentionally smaller than Python/pandas.  It captures the semantic
operations and invariants that must survive lowering to executable code.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .intent_classification import public_directive_text


OPERATOR_PATTERNS: tuple[tuple[str, str], ...] = (
    ("pivot", r"\b(?:pivot|cross[- ]?tabulation|crosstab|row\s+dimension|column\s+dimension|reshape)\b"),
    ("concat_columns", r"\b(?:horizontally\s+concatenate|horizontal\s+concatenation|concatenate\s+.+\s+by\s+column\s+order)\b"),
    (
        "append",
        r"\b(?:append|vertically\s+concatenate|vertical\s+concatenation|concatenate\s+rows|"
        r"concatenate\b[^.\n]{0,160}\bby\s+rows?|row[- ]wise\s+concatenate|union\s+all|"
        r"add\s+.+records?|add\s+.+rows?)\b",
    ),
    ("reorder_rows", r"\b(?:swap|exchange|move|reorder)\b[^.\n]{0,160}\brows?\b"),
    ("reorder_columns", r"\b(?:swap|exchange|move|reorder)\b[^.\n]{0,160}\bcolumns?\b"),
    ("join", r"\b(?:join(?:ing|ed)?|merg(?:e|ing|ed)|match(?:ing|ed)?|lookup|combine\s+(?:the\s+)?tables?)\b"),
    ("aggregate", r"\b(?:group(?:ed)?\b[^.\n]{0,160}\bby|aggregate|aggregation|calculate\b[^.\n]{0,160}\b(?:average|mean|sum|count|minimum|maximum|median|ratio|proportion))\b"),
    ("fill_missing", r"\b(?:fill|impute|missing\s+values?|null\s+values?)\b"),
    ("split", r"\b(?:split|separate)\b"),
    ("map_values", r"\b(?:mapping|map\s+relationship|standardize|standardization|normalize|normalization|replace|transform\s+.+values?)\b"),
    ("filter", r"\b(?:filter|select\s+(?:all\s+)?records?|keep\s+(?:only\s+)?(?:rows?|records?)|remove\s+(?:rows?|records?))\b"),
    ("sort", r"\b(?:sort|order\s+by|ascending|descending|alphabetical(?:ly)?)\b"),
    (
        "derive",
        r"\b(?:calculate|compute|create|generate|add\s+(?:a\s+)?(?:new\s+)?column|"
        r"add\s+(?:a\s+)?(?:new\s+)?[A-Za-z_][A-Za-z0-9_.]*\s+(?:column|field)|"
        r"concatenate|combine\s+.+columns?)\b",
    ),
    (
        "project",
        r"\b(?:retain\s+only|select\s+only\b(?=[^.\n]{0,180}\bcolumns?\b)|"
        r"keep\s+only\b(?=[^.\n]{0,180}\bcolumns?\b)|select\s+the\s+following\s+columns?|output\s+in\s+this\s+order|"
        r"(?:final\s+)?output\s+should\s+contain|delete\s+the\s+original|drop\s+columns?)\b",
    ),
    ("format", r"\b(?:format|decimal\s+places?|round|style|number\s+format)\b"),
    ("workbook_edit", r"\b(?:workbook|worksheet|sheet|cell|excel\s+formula|formula\s+cells?|cell\s+formula|(?:excel|target|source)\s+range|range\s+[A-Z]+\d+)\b"),
)


_CRITICAL_OPERATOR_DIRECTIVES = {
    "pivot": re.compile(
        r"(?:\b(?:create|build|generate|make|insert|produce|reshape)\b"
        r"[^.\n]{0,120}\b(?:pivot|cross[- ]?tabulation|crosstab)\b|"
        r"^\s*(?:please\s+)?(?:pivot|cross[- ]?tabulate)\b)",
        re.IGNORECASE,
    ),
    "join": re.compile(
        r"\b(?:join|merge|match|lookup|combine)\b[^.\n]{0,120}"
        r"\b(?:with|to|on|into|from|tables?|files?|datasets?|records?|rows?)\b",
        re.IGNORECASE,
    ),
    "aggregate": re.compile(
        r"\b(?:group(?:ed)?\b[^.\n]{0,160}\bby|aggregate|summari[sz]e|"
        r"calculate\b[^.\n]{0,160}\b(?:average|mean|sum|count|minimum|"
        r"maximum|median|ratio|proportion))\b",
        re.IGNORECASE,
    ),
    "append": re.compile(
        r"\b(?:append|union\s+all|stack|vertically\s+concatenate|"
        r"concatenate\s+rows?)\b",
        re.IGNORECASE,
    ),
    "concat_columns": re.compile(
        r"\b(?:horizontally\s+concatenate|horizontal\s+concatenation|"
        r"concatenate\b[^.\n]{0,120}\bby\s+column\s+order)\b",
        re.IGNORECASE,
    ),
}


@dataclass
class TabularIRNode:
    node_id: str
    source_rule: str
    source_text: str
    dependencies: list[str]
    input_tables: list[str]
    operations: list[str]
    primary_operation: str
    parameters: dict[str, Any] = field(default_factory=dict)
    columns_read: list[str] = field(default_factory=list)
    columns_created: list[str] = field(default_factory=list)
    columns_removed: list[str] = field(default_factory=list)
    rowset_semantics: str = "row_preserving_or_unspecified"
    grain_before: str = "inherited"
    grain_after: str = "inherited"
    ordering_effect: str = "preserve_unless_operator_changes_order"
    null_policy: str = "preserve_unless_public_rule_changes_nulls"
    cardinality_expectation: str = "unknown"
    can_reorder: bool = False
    confidence: str = "medium"
    public_evidence: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class TabularIRPlan:
    schema_version: str
    modality: str
    numbered_rules: bool
    inputs: list[dict[str, Any]]
    nodes: list[TabularIRNode]
    outputs: list[dict[str, Any]]
    hard_constraints: list[str]
    unresolved_ambiguities: list[dict[str, Any]]
    policy: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["nodes"] = [node.to_dict() for node in self.nodes]
        return payload


def _rule_segments(task: str) -> list[tuple[str, str]]:
    pattern = re.compile(r"(?:^|\n)\s*(?:Processing\s+)?(?:Rule\s*)?(\d+)\s*[:.]\s*", re.IGNORECASE)
    matches = list(pattern.finditer(task or ""))
    if not matches:
        return [("task", (task or "").strip())] if (task or "").strip() else []
    result: list[tuple[str, str]] = []
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(task)
        text = task[match.end() : end].strip()
        # Output declarations frequently trail the final numbered rule.
        text = re.split(r"\n\s*Output\s+file\s*:", text, maxsplit=1, flags=re.IGNORECASE)[0].strip()
        result.append((f"rule_{match.group(1)}", text))
    return result


def _known_columns(data_profile: dict[str, Any] | None) -> list[str]:
    raw = data_profile if isinstance(data_profile, dict) else {}
    result: list[str] = []
    for profile in raw.get("inputs") or []:
        if not isinstance(profile, dict):
            continue
        result.extend(str(column) for column in profile.get("columns") or [])
    return list(dict.fromkeys(result))


def _mentioned_columns(text: str, columns: list[str]) -> list[str]:
    mentions: list[tuple[int, str]] = []
    for column in columns:
        match = re.search(rf"(?<![A-Za-z0-9_]){re.escape(column)}(?![A-Za-z0-9_])", text, re.IGNORECASE)
        if match:
            mentions.append((match.start(), column))
    return [column for _, column in sorted(mentions)]


def _is_column_composition(text: str) -> bool:
    if not re.search(r"\b(?:merge|combine|concatenate)\b", text, re.IGNORECASE):
        return False
    if re.search(r"\b(?:join|match|lookup)\b|\b(?:input|table|result\s+of\s+rule)\s*\d*\b[^.\n]{0,140}\b(?:on|based\s+on)\b", text, re.IGNORECASE):
        return False
    return bool(
        re.search(
            r"\b(?:merge|combine|concatenate)\b[^\n]{0,220}\b(?:columns?|fields?)\b"
            r"[^\n]{0,180}\binto\s+(?:a\s+)?(?:new\s+)?(?:columns?|fields?)\b",
            text,
            re.IGNORECASE,
        )
        or
        re.search(
            r"\b(?:merge|combine|concatenate)\b[^\n]{0,220}\b(?:into|as|to\s+(?:create|generate))\b"
            r"[^\n]{0,100}\b(?:column|field)\b",
            text,
            re.IGNORECASE,
        )
        or re.search(
            r"\b(?:merge|combine|concatenate)\b[^\n]{0,220}\b(?:columns?|fields?)\b[^\n]{0,120}"
            r"\b(?:into|as|to\s+(?:create|generate))\b",
            text,
            re.IGNORECASE,
        )
    )


def _is_group_ordering(text: str) -> bool:
    """Return true when grouping organizes rows without reducing grain."""

    if not re.search(r"\bgroup(?:ed|ing)?\b", text, re.IGNORECASE):
        return False
    has_reducer = bool(
        re.search(
            r"\b(?:calculate|aggregate|summari[sz]e|average|mean|sum|count|minimum|maximum|median|ratio|proportion)\b",
            text,
            re.IGNORECASE,
        )
    )
    if has_reducer:
        return False
    return bool(
        re.search(r"\bretain\s+all\s+columns\b", text, re.IGNORECASE)
        or re.search(r"\b(?:sort|arrange|order)\b[^.\n]{0,180}\b(?:group|within|each)\b", text, re.IGNORECASE)
        or re.search(r"\b(?:group|within\s+each\s+group)\b[^.\n]{0,180}\b(?:sort|arrange|order)\b", text, re.IGNORECASE)
    )


def _operations(text: str) -> list[str]:
    directive = public_directive_text(text)
    found = [
        name
        for name, pattern in OPERATOR_PATTERNS
        if re.search(pattern, directive, re.IGNORECASE)
    ]
    if _is_column_composition(directive):
        found = [item for item in found if item != "join"]
        if "derive" not in found:
            found.insert(0, "derive")
    if _is_group_ordering(directive):
        found = [item for item in found if item != "aggregate"]
        if "sort" not in found:
            found.insert(0, "sort")
        else:
            found.remove("sort")
            found.insert(0, "sort")
    # Split is the row-level operator even when its explanatory clause says
    # "where the date column contains ...".
    if "split" in found:
        found.remove("split")
        found.insert(0, "split")
    # A pivot is a typed reshape whose internal aggregation remains a
    # secondary property, not a standalone groupby node.
    if "pivot" in found:
        found.remove("pivot")
        found.insert(0, "pivot")
    if "concat_columns" in found:
        found.remove("concat_columns")
        found.insert(0, "concat_columns")
    for positional in ("reorder_rows", "reorder_columns"):
        if positional in found:
            found.remove(positional)
            found.insert(0, positional)
    if not found:
        return ["transform"]
    # A pivot includes aggregation internally, but keeping both exposes its
    # value/index grain requirements to validators.
    return found


def _operation_classification_confidence(text: str, operations: list[str]) -> str:
    """Score deterministic classification without treating nouns as commands."""

    directive = public_directive_text(text)
    if not directive or operations == ["transform"]:
        return "low"
    substantive = [item for item in operations if item != "workbook_edit"]
    if not substantive:
        return "medium"
    for operation in substantive:
        action_pattern = _CRITICAL_OPERATOR_DIRECTIVES.get(operation)
        if action_pattern is not None and action_pattern.search(directive) is None:
            return "medium"
    return "high"


def _workbook_mutation_scope(text: str, operations: list[str]) -> dict[str, Any]:
    """Lower explicit whole-workbook/sheet wording into a public mutation scope."""

    global_workbook = bool(
        re.search(r"\b(?:entire|whole)\s+workbook\b", text, re.IGNORECASE)
        or re.search(r"\b(?:all|every)\s+(?:worksheets?|sheets?)\b", text, re.IGNORECASE)
        or re.search(r"\b(?:throughout|across)\s+(?:the\s+)?workbook\b", text, re.IGNORECASE)
    )
    global_sheets = bool(
        re.search(r"\b(?:entire|whole)\s+(?:worksheet|sheet|table)\b", text, re.IGNORECASE)
        or re.search(r"\ball\s+(?:cells|rows|columns)\s+(?:in|of|on)\s+(?:the\s+)?(?:worksheet|sheet|table)\b", text, re.IGNORECASE)
    )
    if not global_workbook and not global_sheets:
        return {}

    facets: set[str] = set()
    if any(item in operations for item in ("map_values", "fill_missing", "derive", "filter", "sort", "reorder_rows", "reorder_columns")):
        facets.update(("cell_values", "cell_formulas", "cell_styles"))
    if "format" in operations:
        facets.add("cell_styles")
    if "reorder_rows" in operations:
        facets.update(("row_dimensions", "merged_ranges", "tables"))
    if "reorder_columns" in operations:
        facets.update(("column_dimensions", "merged_ranges", "tables"))
    if re.search(r"\b(?:merge|unmerge)\s+(?:the\s+)?cells?\b", text, re.IGNORECASE):
        facets.add("merged_ranges")
    if re.search(r"\b(?:row\s+height|hide\s+rows?|unhide\s+rows?)\b", text, re.IGNORECASE):
        facets.add("row_dimensions")
    if re.search(r"\b(?:column\s+width|hide\s+columns?|unhide\s+columns?)\b", text, re.IGNORECASE):
        facets.add("column_dimensions")
    if re.search(r"\b(?:defined|named)\s+(?:name|range)s?\b", text, re.IGNORECASE):
        facets.add("defined_names")
    if re.search(r"\b(?:excel|structured)\s+tables?\b", text, re.IGNORECASE):
        facets.add("tables")
    if re.search(r"\b(?:add|create|delete|remove|rename)\b[^.\n]{0,100}\b(?:worksheet|sheet|tab)s?\b", text, re.IGNORECASE):
        facets.add("sheet_set")
    if re.search(r"\b(?:reorder|move|sort)\b[^.\n]{0,100}\b(?:worksheet|sheet|tab)s?\b", text, re.IGNORECASE):
        facets.add("sheet_order")
    return {
        "mode": "global_workbook" if global_workbook else "global_sheets",
        "allowed_facets": sorted(facets),
        "source": "explicit_public_global_workbook_wording",
    }


def _dependencies(text: str, rule_id: str) -> tuple[list[str], list[str]]:
    mentions: list[tuple[int, str]] = []
    inputs: list[str] = []
    for match in re.finditer(r"\binput\s*(\d+)\b", text, re.IGNORECASE):
        candidate = f"input{match.group(1)}"
        mentions.append((match.start(), candidate))
        inputs.append(candidate)
    for match in re.finditer(r"(?:result\s+of\s+rule|rule)\s*(\d+)", text, re.IGNORECASE):
        candidate = f"rule_{match.group(1)}"
        if candidate != rule_id:
            mentions.append((match.start(), candidate))
    ordered = [candidate for _, candidate in sorted(mentions)]
    return list(dict.fromkeys(ordered)), list(dict.fromkeys(inputs))


_GENERIC_JOIN_KEY_TERMS = {
    "column",
    "columns",
    "common",
    "field",
    "fields",
    "key",
    "keys",
    "matching",
    "shared",
    "such",
    "these",
    "those",
}


def _is_generic_join_key(value: str) -> bool:
    return value.casefold().strip(" _.:") in _GENERIC_JOIN_KEY_TERMS


def _columns_in_public_order(text: str, columns: list[str]) -> list[str]:
    located: list[tuple[int, str]] = []
    for column in columns:
        match = re.search(
            rf"(?<![A-Za-z0-9_]){re.escape(column)}(?![A-Za-z0-9_])",
            text,
            re.IGNORECASE,
        )
        if match:
            located.append((match.start(), column))
    return list(dict.fromkeys(column for _, column in sorted(located)))


def _explicit_paired_join_keys(text: str, mentioned: list[str]) -> tuple[list[str], list[str]]:
    known = {column.casefold(): column for column in mentioned}
    left_keys: list[str] = []
    right_keys: list[str] = []
    source_ref = r"(?:input\s*\d+|(?:the\s+)?result\s+of\s+rule\s*\d+|rule\s*\d+\s+result)"
    source = rf"(?:{source_ref}\s*(?:['\u2019]s)?\s+)?"
    source_suffix = rf"(?:\s+in\s+(?:the\s+)?{source_ref})?"
    article = r"(?:the\s+)?"
    pattern = re.compile(
        source
        + article
        + r"([A-Za-z_][A-Za-z0-9_.]*)\s+(?:column|field)"
        + source_suffix
        + r"\s+(?:with|to|=)\s+"
        + source
        + article
        + r"([A-Za-z_][A-Za-z0-9_.]*)\s+(?:column|field)"
        + source_suffix
        + r"\b",
        re.IGNORECASE,
    )
    for match in pattern.finditer(text):
        left = known.get(match.group(1).casefold())
        right = known.get(match.group(2).casefold())
        if not left or not right or _is_generic_join_key(left) or _is_generic_join_key(right):
            continue
        left_keys.append(left)
        right_keys.append(right)
    return list(dict.fromkeys(left_keys)), list(dict.fromkeys(right_keys))


def _listed_join_keys(text: str, mentioned: list[str]) -> list[str]:
    clauses = re.finditer(
        r"\b(?:based\s+on|using|on|through)\b\s+(?:the\s+)?"
        r"(?P<body>[^.\n]{1,220}?)\s+(?:as\s+)?(?:key\s+)?(?:columns?|fields?)\b",
        text,
        re.IGNORECASE,
    )
    best: list[str] = []
    for match in clauses:
        body = re.split(
            r"\b(?:finally|handling|including|output|retain(?:ing)?|preserv(?:e|ing)|keep(?:ing)?|"
            r"add(?:ing)?|merge|join|calculate|compute|fill|replace)\b",
            match.group("body"),
            maxsplit=1,
            flags=re.IGNORECASE,
        )[0]
        ordered = [
            column
            for column in _columns_in_public_order(body, mentioned)
            if not _is_generic_join_key(column)
        ]
        if len(ordered) > len(best):
            best = ordered
    matching_clauses = re.finditer(
        r"\bmatch(?:ing)?\s+(?P<body>[^.\n]{1,180}?)\s+(?:with|in)\s+"
        r"(?:corresponding\b|(?:the\s+)?(?:input\s*\d+|result\s+of\s+rule\s*\d+))",
        text,
        re.IGNORECASE,
    )
    for match in matching_clauses:
        ordered = [
            column
            for column in _columns_in_public_order(match.group("body"), mentioned)
            if not _is_generic_join_key(column)
        ]
        if len(ordered) > len(best):
            best = ordered
    return best


def _join_parameters(text: str, mentioned: list[str]) -> dict[str, Any]:
    if not re.search(r"\b(?:join|merge|match(?:ing|ed)?|lookup)\b", text, re.IGNORECASE):
        return {}
    if _is_column_composition(text):
        return {}
    row_retention = "unspecified"
    semantic_entity_resolution = bool(
        re.search(r"semantically\s+(?:identical|same)|same\s+.+entity|pointing\s+to\s+the\s+same", text, re.IGNORECASE)
    )
    integrated_entity_union = bool(
        semantic_entity_resolution
        and re.search(r"retain(?:ing)?\s+all\s+columns", text, re.IGNORECASE)
        and re.search(r"remove\s+duplicate|deduplicat", text, re.IGNORECASE)
    )
    if re.search(r"\bleft\s+(?:outer\s+)?join\b", text, re.IGNORECASE) or re.search(
        r"(?:retain(?:ing)?|preserv(?:e|ing)|keep(?:ing)?)\s+all\s+(?:rows|records)\s+from\s+(?:the\s+)?(?:left|current|result|input\s*\d+)",
        text,
        re.IGNORECASE,
    ) or re.search(
        r"(?:unmatched|not\s+matched)\s+(?:rows|records)?\s*(?:in|from)\s+(?:the\s+)?(?:left|input\s*\d+)"
        r"[^.\n]{0,160}\b(?:fill|retain|preserve|keep)",
        text,
        re.IGNORECASE,
    ) or re.search(
        r"(?:retain(?:ing)?|preserve|keep)\s+all\s+columns\s+from\s+[^.\n]{1,180}?\s+and\s+"
        r"(?:the\s+)?[^.\n]{1,120}?\s+columns?\s+from\s+",
        text,
        re.IGNORECASE,
    ):
        row_retention = "left"
    elif re.search(r"\binner\s+join\b|successfully\s+matched|matched\s+(?:records|results)|intersection|records?\s+with\s+common", text, re.IGNORECASE):
        row_retention = "matched_only"
    elif integrated_entity_union:
        row_retention = "full_outer"
    paired_left, paired_right = _explicit_paired_join_keys(text, mentioned)
    listed_keys = _listed_join_keys(text, mentioned)
    key_pair: list[str] = []
    key_mode = "unresolved"
    public_left_keys: list[str] = []
    public_right_keys: list[str] = []
    binding_source = "unresolved"
    same_name_equality = bool(
        len(listed_keys) >= 2
        and re.search(r"\bboth\b[^.\n]{0,180}\b(?:exactly\s+)?match\b", text, re.IGNORECASE)
    )
    if not same_name_equality and len(listed_keys) >= 2:
        same_name_equality = bool(
            re.search(r"\b(?:composite|combination)\b[^.\n]{0,120}\b(?:key|match)", text, re.IGNORECASE)
        )
    if paired_left and len(paired_left) == len(paired_right):
        public_left_keys = paired_left
        public_right_keys = paired_right
        key_pair = [paired_left[0], paired_right[0]] if len(paired_left) == 1 else []
        key_mode = "paired_columns"
        binding_source = "explicit_left_right_mapping"
    elif len(listed_keys) >= 3 or same_name_equality:
        public_left_keys = listed_keys
        public_right_keys = listed_keys
        key_pair = listed_keys
        key_mode = "composite_same_name"
        binding_source = "explicit_same_name_key_list" if len(listed_keys) >= 3 else "explicit_same_name_key_equality"
    elif listed_keys:
        key_pair = listed_keys if len(listed_keys) == 2 else [listed_keys[0], listed_keys[0]]
        binding_source = "public_key_phrase"
    if not key_pair and not public_left_keys:
        same_key = re.search(
            r"\b(?:join|merge|match(?:ing)?)\b[^.\n]{0,220}\b(?:by|on|through)\s+(?:the\s+)?"
            r"([A-Za-z_][A-Za-z0-9_.]*)\s+(?:columns?|fields?)\b",
            text,
            re.IGNORECASE,
        )
        if same_key and not _is_generic_join_key(same_key.group(1)):
            key_pair = [same_key.group(1), same_key.group(1)]
            binding_source = "public_single_key_phrase"
    vague_key_discovery = bool(
        re.search(
            r"\b(?:identify|infer|find|discover)\b[^.\n]{0,100}\b(?:common|matching|shared|same\s+meaning)?\s*key\s+(?:columns?|fields?)\b",
            text,
            re.IGNORECASE,
        )
    )
    pre_join_group_keys: list[str] = []
    if re.search(r"\bgroup\b[^.\n]{0,180}\bseparately\b[^.\n]{0,180}\bmerge", text, re.IGNORECASE):
        group_match = re.search(
            r"\bgroup\b[^.\n]{0,120}\bby\s+(?:the\s+)?([A-Za-z_][A-Za-z0-9_.]*)\s+(?:columns?|fields?)\b",
            text,
            re.IGNORECASE,
        )
        if group_match:
            pre_join_group_keys = [group_match.group(1)]
    result = {
        "row_retention": row_retention,
        "public_key_pair": key_pair,
        "key_mode": key_mode
        if key_mode != "unresolved"
        else "composite_or_paired_requires_profile_binding"
        if len(key_pair) == 2 and key_pair[0] != key_pair[1]
        else "same_name_single_key"
        if key_pair
        else "unresolved",
        "key_binding_source": binding_source,
        "candidate_key_columns": mentioned,
        "retain_all_columns": bool(re.search(r"retain(?:ing)?\s+all\s+columns", text, re.IGNORECASE)),
        "semantic_key_discovery_required": semantic_entity_resolution or vague_key_discovery,
        "entity_resolution_mode": "integrated_union" if integrated_entity_union else "matched_entities" if semantic_entity_resolution else "none",
        "pre_join_group_keys": pre_join_group_keys,
    }
    if public_left_keys and public_right_keys:
        result["public_left_keys"] = public_left_keys
        result["public_right_keys"] = public_right_keys
    return result


def _resolve_join_key_mode(join: dict[str, Any], data_profile: dict[str, Any] | None) -> dict[str, Any]:
    if not join:
        return join
    public_left = [str(item) for item in join.get("public_left_keys") or [] if str(item)]
    public_right = [str(item) for item in join.get("public_right_keys") or [] if str(item)]
    if public_left and len(public_left) == len(public_right):
        return join
    keys = [str(item) for item in join.get("public_key_pair") or [] if str(item)]
    if len(keys) > 2:
        join["key_mode"] = "composite_same_name"
        join["public_left_keys"] = keys
        join["public_right_keys"] = keys
        return join
    if len(keys) != 2:
        return join
    if keys[0].casefold() == keys[1].casefold():
        join["key_mode"] = "same_name_single_key"
        join["public_left_keys"] = [keys[0]]
        join["public_right_keys"] = [keys[1]]
        return join
    profiles = (data_profile or {}).get("inputs") if isinstance(data_profile, dict) else []
    both_present = 0
    for profile in profiles or []:
        if not isinstance(profile, dict):
            continue
        columns = {str(item).casefold() for item in profile.get("columns") or []}
        if {keys[0].casefold(), keys[1].casefold()}.issubset(columns):
            both_present += 1
    if both_present >= 2:
        join["key_mode"] = "composite_same_name"
        join["public_left_keys"] = keys
        join["public_right_keys"] = keys
    else:
        join["key_mode"] = "paired_columns"
        join["public_left_keys"] = [keys[0]]
        join["public_right_keys"] = [keys[1]]
    return join


def _sort_parameters(text: str, mentioned: list[str]) -> dict[str, Any]:
    if not re.search(r"\b(?:sort|arrange|order\s+by|ascending|descending|alphabetical(?:ly)?)\b", text, re.IGNORECASE):
        return {}
    return {
        "columns_in_public_order": mentioned,
        "default_direction": "descending" if re.search(r"descending", text, re.IGNORECASE) else "ascending",
        "stable_ties_required": len(mentioned) > 1,
        "grouping_without_reduction": _is_group_ordering(text),
    }


def _bucketize_parameters(text: str, mentioned: list[str], created: list[str]) -> dict[str, Any]:
    if not re.search(r"\b(?:categorize|categorise|categorized|categorised|bucket|band|classify)\b", text, re.IGNORECASE):
        return {}
    target_match = re.search(
        r"\badd(?:ing|s|ed)?\s+(?:a\s+)?(?:new\s+)?column\s+[`'\"]?([A-Za-z_][A-Za-z0-9_.]*)",
        text,
        re.IGNORECASE,
    )
    source_match = re.search(
        r"\b(?:categorized|categorised|categorize|categorise|classify|classified)\s+(?:by|based\s+on)\s+"
        r"(?:the\s+)?[`'\"]?([A-Za-z_][A-Za-z0-9_.]*)",
        text,
        re.IGNORECASE,
    )
    target = target_match.group(1) if target_match else (created[0] if created else "")
    source = source_match.group(1) if source_match else next((item for item in mentioned if item != target), "")
    intervals: list[dict[str, Any]] = []
    occupied: list[tuple[int, int]] = []
    number = r"-?\d+(?:\.\d+)?"
    label = r"[`'\"](?P<label>[^`'\"]+)[`'\"]"
    range_pattern = re.compile(
        rf"(?P<low>{number})\s*(?:to|[-\u2013\u2014])\s*(?P<high>{number})\s+as\s+{label}",
        re.IGNORECASE,
    )
    for match in range_pattern.finditer(text):
        intervals.append(
            {
                "lower": float(match.group("low")),
                "lower_inclusive": True,
                "upper": float(match.group("high")),
                "upper_inclusive": True,
                "label": match.group("label"),
                "public_phrase": match.group(0),
            }
        )
        occupied.append(match.span())
    comparator_pattern = re.compile(
        rf"(?P<operator>less\s+than(?:\s+or\s+equal\s+to)?|greater\s+than(?:\s+or\s+equal\s+to)?|at\s+least|at\s+most|above|below)\s+"
        rf"(?P<boundary>{number})\s+as\s+{label}",
        re.IGNORECASE,
    )
    for match in comparator_pattern.finditer(text):
        if any(start <= match.start() < end for start, end in occupied):
            continue
        operator = re.sub(r"\s+", " ", match.group("operator").casefold()).strip()
        boundary = float(match.group("boundary"))
        lower = boundary if operator.startswith(("greater", "at least", "above")) else None
        upper = boundary if operator.startswith(("less", "at most", "below")) else None
        intervals.append(
            {
                "lower": lower,
                "lower_inclusive": operator in {"greater than or equal to", "at least"},
                "upper": upper,
                "upper_inclusive": operator in {"less than or equal to", "at most"},
                "label": match.group("label"),
                "public_phrase": match.group(0),
            }
        )
    return {
        "source_column": source,
        "output_column": target,
        "intervals": intervals,
        "boundary_audit_required": bool(intervals),
        "gap_policy": "do_not_silently_fill_publicly_uncovered_boundaries",
        "overlap_policy": "reject_overlapping_labels_unless_public_priority_is_explicit",
    }


def _split_parameters(text: str, created: list[str]) -> dict[str, Any]:
    if not re.search(r"\b(?:split|separate)\b", text, re.IGNORECASE):
        return {}
    delimiter_match = re.search(
        r"\b(?:by|using)\s+(?:the\s+)?['\"](?P<delimiter>[^'\"]+)['\"]\s+delimiter\b",
        text,
        re.IGNORECASE,
    )
    explicit_cleanup = bool(
        re.search(
            r"\b(?:trim|strip|remove|delete)\b[^.\n]{0,140}\b(?:prefix|suffix|whitespace|characters?|from\s+(?:the\s+)?(?:parts?|fragments?))\b",
            text,
            re.IGNORECASE,
        )
    )
    return {
        "delimiter": delimiter_match.group("delimiter") if delimiter_match else None,
        "output_columns": list(created),
        "preserve_fragment_text_exactly": not explicit_cleanup,
        "post_split_cleanup_publicly_requested": explicit_cleanup,
    }


def _derive_parameters(text: str, mentioned: list[str], created: list[str]) -> dict[str, Any]:
    if not created or not re.search(
        r"\b(?:merge|combine|concatenate|create|generate|derive)\b",
        text,
        re.IGNORECASE,
    ):
        return {}
    format_match = re.search(r"\bin\s+the\s+format\s+['\"](?P<format>[^'\"]+)['\"]", text, re.IGNORECASE)
    explicit_cleanup = bool(
        re.search(
            r"\b(?:trim|strip|clean|normalize|standardize|remove)\b[^.\n]{0,120}"
            r"\b(?:source|component|part|value|whitespace|prefix|suffix|characters?)\b",
            text,
            re.IGNORECASE,
        )
    )
    source_columns = [
        column
        for column in mentioned
        if column.casefold() not in {item.casefold() for item in created}
    ]
    return {
        "output_columns": list(created),
        "source_columns": source_columns,
        "public_format_literal": format_match.group("format") if format_match else None,
        "preserve_source_fragments_exactly": not explicit_cleanup,
        "source_cleanup_publicly_requested": explicit_cleanup,
        "constraint": (
            "apply later comparison normalization to a helper key derived from the completed output; "
            "do not silently clean source fragments while constructing the displayed value"
        ),
    }


def _positional_parameters(text: str) -> dict[str, Any]:
    rows = re.search(
        r"\bswap\b[^.\n]{0,100}\bfirst\s+(\d+)\s+rows?\b[^.\n]{0,100}\blast\s+(\d+)\s+rows?\b",
        text,
        re.IGNORECASE,
    )
    columns = re.search(
        r"\bswap\b[^.\n]{0,120}\b(?:positions?\s+of\s+)?(?:the\s+)?(\d+)(?:st|nd|rd|th)?\s+columns?\b"
        r"[^.\n]{0,80}\b(?:and|with)\s+(?:the\s+)?(\d+)(?:st|nd|rd|th)?\s+columns?\b",
        text,
        re.IGNORECASE,
    )
    if rows:
        return {
            "axis": "rows",
            "operation": "swap_edge_blocks",
            "first_count": int(rows.group(1)),
            "last_count": int(rows.group(2)),
            "minimum_non_overlapping_rows": int(rows.group(1)) + int(rows.group(2)),
            "on_overlap": "preserve_rows_and_order_unless_public_text_defines_overlap",
        }
    if columns:
        return {
            "axis": "columns",
            "operation": "swap_positions",
            "public_positions_1_based": [int(columns.group(1)), int(columns.group(2))],
            "implementation_positions_0_based": [int(columns.group(1)) - 1, int(columns.group(2)) - 1],
        }
    return {}


def _projection_parameters(text: str, mentioned: list[str]) -> dict[str, Any]:
    explicit = re.search(
        r"\b(?:select\s+only\b(?=[^.\n]{0,180}\bcolumns?\b)|"
        r"keep\s+only\b(?=[^.\n]{0,180}\bcolumns?\b)|select\s+the\s+following\s+columns|"
        r"(?:final\s+)?output\s+should\s+contain\s+the\s+following\s+columns|"
        r"output\s+(?:all\s+columns\s+)?(?:in\s+)?(?:this|the)\s+order)\b",
        text,
        re.IGNORECASE,
    )
    if explicit:
        clause = text[explicit.end() :]
        nested_order = re.search(
            r"\b(?:and\s+)?output\s+(?:all\s+columns\s+)?(?:in\s+)?(?:this|the)\s+order\s*:",
            clause,
            re.IGNORECASE,
        )
        if nested_order:
            clause = clause[nested_order.end() :]
        clause = re.sub(
            r"^\s*(?:\(\s*in\s+order\s*\)\s*)?(?:(?:in\s+)?(?:this|the)\s+order\s*)?:\s*",
            "",
            clause,
            flags=re.IGNORECASE,
        )
        clause = re.split(r"[.\n]", clause, maxsplit=1)[0]
        requested_labels = [
            re.sub(r"^(?:and\s+|the\s+)", "", item.strip(" :;"), flags=re.IGNORECASE)
            for item in clause.split(",")
            if item.strip(" :;")
        ]
        if len(requested_labels) == 1 and re.search(r"\s+and\s+", requested_labels[0], re.IGNORECASE):
            requested_labels = [
                item.strip()
                for item in re.split(r"\s+and\s+", requested_labels[0], flags=re.IGNORECASE)
                if item.strip()
            ]
        positions: list[tuple[int, str]] = []
        for column in mentioned:
            match = re.search(rf"(?<![A-Za-z0-9_]){re.escape(column)}(?![A-Za-z0-9_])", clause, re.IGNORECASE)
            if match:
                positions.append((match.start(), column))
        ordered = [column for _, column in sorted(positions)]
        direct_named_projection = re.search(
            r"\b(?:select|keep)\s+only\b(?=[^.\n]{0,180}\bcolumns?\b)",
            text,
            re.IGNORECASE,
        )
        if direct_named_projection and ordered:
            requested_labels = list(ordered)
        return {
            "mode": "explicit_order",
            "ordered_columns": ordered or mentioned,
            "requested_labels": requested_labels,
        }
    if re.search(r"\boutput\s+all\s+columns\b", text, re.IGNORECASE):
        return {"mode": "all_current_columns", "ordered_columns": []}
    return {}


def _aggregate_parameters(text: str, mentioned: list[str]) -> dict[str, Any]:
    if not re.search(r"\b(?:group(?:ed)?\b[^.\n]{0,180}\bby|aggregate|average|mean|sum|count|minimum|maximum)\b", text, re.IGNORECASE):
        return {}
    functions = []
    for name, pattern in (
        ("mean", r"\b(?:average|mean)\b"),
        ("sum", r"\bsum\b"),
        ("count", r"\bcount\b"),
        ("min", r"\b(?:minimum|min)\b"),
        ("max", r"\b(?:maximum|max)\b"),
        ("ratio", r"\b(?:ratio|proportion|percentage|percent)\b"),
    ):
        if re.search(pattern, text, re.IGNORECASE):
            functions.append(name)
    group_keys: list[str] = []
    group_match = re.search(
        r"\bgroup\b[^.\n]{0,160}?\bby\s+(?:the\s+)?(?P<keys>[A-Za-z_][A-Za-z0-9_.]*"
        r"(?:\s*(?:,|and)\s*(?:the\s+)?[A-Za-z_][A-Za-z0-9_.]*)*)\s*(?:columns?|fields?)?\b",
        text,
        re.IGNORECASE,
    )
    if group_match:
        group_keys = re.findall(r"[A-Za-z_][A-Za-z0-9_.]*", group_match.group("keys"))
        group_keys = [
            item
            for item in group_keys
            if item.casefold()
            not in {"and", "the", "calculate", "sum", "all", "numeric", "columns", "fields", "sort", "arrange"}
        ]
    if not group_keys:
        same_match = re.search(
            r"\b(?:with\s+the\s+same|same)\s+(?P<keys>[A-Za-z_][A-Za-z0-9_.]*"
            r"(?:\s*(?:,|and)\s*[A-Za-z_][A-Za-z0-9_.]*)*)\b",
            text,
            re.IGNORECASE,
        )
        if same_match:
            group_keys = re.findall(r"[A-Za-z_][A-Za-z0-9_.]*", same_match.group("keys"))
            group_keys = [item for item in group_keys if item.casefold() != "and"]
    output_columns: list[str] = []
    output_match = re.search(r"\boutput\s+columns?\s+(?:are|:)\s*(?P<columns>[^.\n]+)", text, re.IGNORECASE)
    if not output_match:
        output_match = re.search(
            r"\bresults?\s+containing\s+(?:\w+\s+)?fields?\s*:\s*(?P<columns>[^.\n]+)",
            text,
            re.IGNORECASE,
        )
    if not output_match:
        output_match = re.search(
            r"\b(?:results?|summary\s+table|output\s+table|table)\s+"
            r"(?:containing|with)\s+(?:(?:\w+|\d+)\s+)?(?:fields?|columns?)\s*:\s*"
            r"(?P<columns>[^.\n]+)",
            text,
            re.IGNORECASE,
        )
    if not output_match:
        output_match = re.search(
            r"\b(?:aggregated\s+)?column\s+names?\s+(?:are\s+)?(?P<columns>[^.\n]+)",
            text,
            re.IGNORECASE,
        )
    if not output_match:
        output_match = re.search(
            r"\b(?:summary\s+table|intermediate\s+results?)\s+(?:with|containing)\s+"
            r"(?:column\s+names?\s+|columns?\s+)?(?P<columns>[^.\n]+)",
            text,
            re.IGNORECASE,
        )
    if not output_match:
        output_match = re.search(
            r"\bresults?\s+contains?\s+(?:(?:\w+|\d+)\s+)?columns?\s*:\s*(?P<columns>[^.\n]+)",
            text,
            re.IGNORECASE,
        )
    if output_match:
        output_columns = re.findall(r"[A-Za-z_][A-Za-z0-9_.]*", output_match.group("columns"))
        output_columns = [
            item
            for item in output_columns
            if item.casefold() not in {"and", "column", "columns", "respectively"}
        ]
    for match in re.finditer(
        r"\b(?:average|mean|sum|count|minimum|maximum|min|max|median)\b[^,.;\n]{0,120}?"
        r"\b(?:as|named?\s+(?:the\s+)?result\s+as)\s+([A-Za-z_][A-Za-z0-9_.]*)\b",
        text,
        re.IGNORECASE,
    ):
        output_columns.append(match.group(1))
    representative_columns: list[str] = []
    representative_match = re.search(
        r"\bretain\s+(?P<columns>[^.;\n]{1,180}?)\s+as\s+representative\s+(?:columns?|fields?)\b",
        text,
        re.IGNORECASE,
    )
    if representative_match:
        body = representative_match.group("columns")
        representative_columns = [
            column
            for column in mentioned
            if re.search(rf"(?<![A-Za-z0-9_]){re.escape(column)}(?![A-Za-z0-9_])", body, re.IGNORECASE)
        ]
    return {
        "referenced_columns": mentioned,
        "aggregate_functions": functions,
        "group_keys": list(dict.fromkeys(group_keys)),
        "declared_output_columns": list(dict.fromkeys(output_columns)),
        "representative_columns": representative_columns,
        "reduces_grain": not _is_group_ordering(text),
    }


def _created_removed_columns(text: str, mentioned: list[str]) -> tuple[list[str], list[str]]:
    created: list[str] = []
    removed: list[str] = []
    multi_columns = re.search(
        r"\binto\s+(?:two|three|four|\d+)\s+columns?\s*:?[\s]*(?P<columns>[^.;\n]+?)(?=\s*,?\s*(?:keeping|retain|with|where|if)\b|$)",
        text,
        re.IGNORECASE,
    )
    if multi_columns:
        created.extend(
            item
            for item in re.findall(r"[A-Za-z_][A-Za-z0-9_.]*", multi_columns.group("columns"))
            if item.casefold() != "and"
        )
    output_columns = re.search(r"\boutput\s+columns?\s+(?:are|:)\s*(?P<columns>[^.\n]+)", text, re.IGNORECASE)
    if output_columns:
        created.extend(
            item
            for item in re.findall(r"[A-Za-z_][A-Za-z0-9_.]*", output_columns.group("columns"))
            if item.casefold() != "and"
        )
    containing_fields = re.search(
        r"\bresults?\s+containing\s+(?:\w+\s+)?fields?\s*:\s*(?P<columns>[^.\n]+)",
        text,
        re.IGNORECASE,
    )
    if containing_fields:
        created.extend(
            item
            for item in re.findall(r"[A-Za-z_][A-Za-z0-9_.]*", containing_fields.group("columns"))
            if item.casefold() != "and"
        )
    creation_patterns = (
        r"(?:into|as|named?|generate|create|add)\s+(?:a\s+)?(?:new\s+)?(?!new\b)([A-Za-z_][A-Za-z0-9_.]*)\s+(?:columns?|fields?)\b",
        r"(?:generate|create|add|into)\s+(?:a\s+)?(?:new\s+)?(?:columns?|fields?)\s+([A-Za-z_][A-Za-z0-9_.]*)\b",
        r"(?:into|as)\s+(?:a\s+)?(?:new\s+)?(?:complete\s+)?[^.\n]{0,80}?\b(?:columns?|fields?)\s*\(([A-Za-z_][A-Za-z0-9_.]*)\)",
        r"(?:renamed?|name\s+the\s+result)\s+(?:as|to)?\s*([A-Za-z_][A-Za-z0-9_.]*)\b",
        r"(?:obtain|produce|yield|adding|add)\s+(?:as\s+)?(?:a\s+)?new\s+(?:columns?|fields?)\s+([A-Za-z_][A-Za-z0-9_.]*)\b",
        r"(?:obtain|produce|yield|adding|add)\s+(?:as\s+)?(?:a\s+)?new\s+([A-Za-z_][A-Za-z0-9_.]*)\s+(?:columns?|fields?)\b",
        r"(?:into|as|named?|generate|create|add)\s+(?:a\s+)?(?:new\s+)?(?:columns?|fields?)\s+['\"]?([A-Za-z_][A-Za-z0-9_.]*)['\"]?\b",
        r"\badd\s+(?:a\s+)?(?:new\s+)?([A-Za-z_][A-Za-z0-9_.]*)\s+(?:column|field)\b",
    )
    for pattern in creation_patterns:
        for match in re.finditer(pattern, text, re.IGNORECASE):
            candidate = match.group(1)
            if candidate.casefold() not in {"new", "two", "three", "four", "all"}:
                created.append(candidate)
    name_result = re.search(r"name\s+the\s+result\s+columns?\s+as\s+([^.;\n]+)", text, re.IGNORECASE)
    if name_result:
        created.extend(re.findall(r"[A-Za-z_][A-Za-z0-9_.]*", name_result.group(1)))
    removal_clause = re.search(
        r"\b(?:delet(?:e|ing)|drop(?:ping)?|remov(?:e|ing))\s+(?:the\s+)?(?:original\s+)?"
        r"(?P<columns>[A-Za-z_][A-Za-z0-9_.]*(?:\s*(?:,|and)\s*[A-Za-z_][A-Za-z0-9_.]*)*)\s*(?:columns?|fields?)?\b",
        text,
        re.IGNORECASE,
    )
    if removal_clause:
        removed.extend(
            item
            for item in re.findall(r"[A-Za-z_][A-Za-z0-9_.]*", removal_clause.group("columns"))
            if item.casefold() != "and"
        )
    quoted_removal = re.search(
        r"\b(?:delet(?:e|ing)|drop(?:ping)?|remov(?:e|ing))\s+(?:the\s+)?(?:original\s+)?"
        r"(?P<columns>['\"][A-Za-z_][A-Za-z0-9_.]*['\"](?:\s*(?:,|and)\s*['\"][A-Za-z_][A-Za-z0-9_.]*['\"])*)",
        text,
        re.IGNORECASE,
    )
    if quoted_removal:
        removed.extend(re.findall(r"['\"]([A-Za-z_][A-Za-z0-9_.]*)['\"]", quoted_removal.group("columns")))
    for match in re.finditer(r"(?:delete|drop|remove)\s+(?:the\s+)?(?:original\s+)?([A-Za-z_][A-Za-z0-9_.]*)", text, re.IGNORECASE):
        if match.group(1).casefold() not in {"duplicate", "duplicates", "rows", "records", "original"}:
            removed.append(match.group(1))
    # Known profile columns are authoritative spellings when regex output is a
    # prose token rather than a real column.
    known = {column.casefold(): column for column in mentioned}
    created = [known.get(column.casefold(), column) for column in created]
    if re.search(r"\bas\s+(?:the\s+)?row\s+index\b", text, re.IGNORECASE):
        created = [column for column in created if column.casefold() != "index"]
    removed = [
        known.get(column.casefold(), column)
        for column in removed
        if column.casefold() not in {"original", "column", "columns", "field", "fields"}
    ]
    return list(dict.fromkeys(created)), list(dict.fromkeys(removed))


def _row_semantics(operations: list[str], text: str) -> tuple[str, str, str]:
    if "aggregate" in operations or "pivot" in operations:
        return "row_reducing_or_reshaping", "group_or_pivot_grain", "reduced_or_reshaped"
    if "filter" in operations:
        return "subset_of_input_rows", "inherited", "non_increasing"
    if "append" in operations:
        return "input_rows_plus_appended_rows", "aligned_union_grain", "non_decreasing"
    if "concat_columns" in operations:
        return "row_position_aligned_column_union", "row_position_grain", "max_input_rows_without_cartesian_expansion"
    if "reorder_rows" in operations or "reorder_columns" in operations:
        return "row_preserving", "inherited", "equal"
    if "join" in operations:
        join = _join_parameters(text, [])
        if join.get("row_retention") == "full_outer":
            return "all_entities_from_both_inputs_with_match_coalescing", "entity_union_grain", "at_least_max_input_rows_minus_matches"
        if join.get("row_retention") == "left" or re.search(r"retain\s+all\s+(?:rows|records)", text, re.IGNORECASE):
            return "left_rows_retained_with_possible_expansion", "join_grain", "at_least_left_rows"
        return "matched_or_unspecified_join_rows", "join_grain", "data_dependent"
    return "row_preserving", "inherited", "equal"


def _ambiguities(node: TabularIRNode) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    join = node.parameters.get("join") if isinstance(node.parameters, dict) else {}
    if isinstance(join, dict) and join.get("semantic_key_discovery_required") and not join.get("public_key_pair"):
        result.append(
            {
                "node_id": node.node_id,
                "kind": "join_key_binding",
                "message": "The public rule requires semantic key discovery; bind keys from public profile overlap and uniqueness before code.",
                "resolution_gate": "profiled_key_pair_and_cardinality_check",
            }
        )
    if node.confidence != "high":
        result.append(
            {
                "node_id": node.node_id,
                "kind": "operation_classification",
                "message": (
                    "No high-confidence action/object operator was extracted; "
                    "the model planner must classify this rule explicitly and "
                    "cite the public instruction."
                ),
                "resolution_gate": "model_operation_plan",
            }
        )
    return result


def build_tabular_ir(
    *,
    task_objective: str,
    workspace_manifest: list[dict[str, Any]],
    data_profiling: dict[str, Any] | None,
    workbook_task_contract: dict[str, Any] | None = None,
    default_output_name: str = "gt.csv",
) -> dict[str, Any]:
    columns = _known_columns(data_profiling)
    segments = _rule_segments(task_objective or "")
    numbered = bool(segments and segments[0][0].startswith("rule_"))
    workbook_inputs = any(
        str(item.get("suffix") or Path(str(item.get("local_name") or "")).suffix).casefold()
        in {".xlsx", ".xlsm", ".xltx", ".xltm", ".xls"}
        for item in workspace_manifest
    )
    nodes: list[TabularIRNode] = []
    ambiguities: list[dict[str, Any]] = []
    for index, (rule_id, text) in enumerate(segments, start=1):
        directive = public_directive_text(text)
        operations = _operations(directive)
        if not workbook_inputs and "workbook_edit" in operations:
            operations = [item for item in operations if item != "workbook_edit"] or ["transform"]
        dependencies, input_tables = _dependencies(directive, rule_id)
        if numbered and not dependencies and index > 1:
            dependencies = [nodes[-1].node_id]
        mentioned = _mentioned_columns(directive, columns)
        created, removed = _created_removed_columns(directive, mentioned)
        rowset, grain_after, cardinality = _row_semantics(operations, directive)
        join_parameters = _resolve_join_key_mode(_join_parameters(directive, mentioned), data_profiling)
        aggregate_parameters = (
            _aggregate_parameters(directive, mentioned)
            if any(item in operations for item in ("aggregate", "pivot"))
            else {}
        )
        parameters = {
            "join": join_parameters,
            "aggregate": aggregate_parameters,
            "sort": _sort_parameters(directive, mentioned),
            "bucketize": _bucketize_parameters(directive, mentioned, created),
            "split": _split_parameters(directive, created),
            "derive": _derive_parameters(directive, mentioned, created),
            "positional": _positional_parameters(directive),
            "projection": _projection_parameters(directive, mentioned),
            "workbook_mutation_scope": _workbook_mutation_scope(directive, operations),
            "sequential_rule_position": index,
        }
        parameters = {key: value for key, value in parameters.items() if value not in ({}, [], "")}
        node = TabularIRNode(
            node_id=rule_id if rule_id != "task" else "op_1",
            source_rule=rule_id,
            source_text=text,
            dependencies=dependencies,
            input_tables=input_tables,
            operations=operations,
            primary_operation=operations[0],
            parameters=parameters,
            columns_read=mentioned,
            columns_created=created,
            columns_removed=removed,
            rowset_semantics=rowset,
            grain_after=grain_after,
            ordering_effect="defines_order" if any(op in operations for op in ("sort", "reorder_rows", "reorder_columns")) else "invalidates_prior_order" if any(op in operations for op in ("join", "aggregate", "pivot", "append")) else "preserves_order",
            null_policy="changes_missing_values" if "fill_missing" in operations else "preserve_unless_public_rule_changes_nulls",
            cardinality_expectation=cardinality,
            can_reorder=False if numbered else operations == ["project"],
            confidence=_operation_classification_confidence(directive, operations),
            public_evidence=[directive] if directive else [],
        )
        nodes.append(node)
        for column in created:
            if column.casefold() not in {item.casefold() for item in columns}:
                columns.append(column)
        ambiguities.extend(_ambiguities(node))

    input_contracts = []
    for index, item in enumerate(workspace_manifest, start=1):
        input_contracts.append(
            {
                "input_id": f"input{int(item.get('input_index') or index)}",
                "local_name": str(item.get("local_name") or Path(str(item.get("workspace_path") or "")).name),
                "suffix": str(item.get("suffix") or ""),
                "public_sha256": str(item.get("sha256") or ""),
            }
        )
    output_name = default_output_name or "gt.csv"
    active_task = public_directive_text(task_objective or "")
    output_match = re.search(r"Output\s+file\s*:\s*([^\s(,;]+)", active_task, re.IGNORECASE)
    if output_match:
        output_name = output_match.group(1)
    ordered_output_columns: list[str] = []
    output_columns_match = re.search(
        r"(?:"
        r"(?:containing|including|include(?:s|d)?|with)\s+(?:the\s+following\s+)?(?:columns?|fields?)"
        r"|column\s+order"
        r"|output\s+all\s+columns\s+in\s+the\s+order"
        r")\s*:\s*(?P<columns>[^.\n]+)",
        active_task,
        re.IGNORECASE,
    )
    if output_columns_match:
        columns_text = re.split(
            r",?\s+(?:outputting|retaining|preserving|ordered|sorted)\b",
            output_columns_match.group("columns"),
            maxsplit=1,
            flags=re.IGNORECASE,
        )[0]
        ordered_output_columns = [
            item.strip().strip("`'\"")
            for item in columns_text.split(",")
            if item.strip().strip("`'\"")
        ]
    modality = "workbook" if any(item.get("suffix") in {".xlsx", ".xlsm", ".xls"} for item in input_contracts) else "csv"
    if workbook_task_contract:
        modality = "workbook"
    plan = TabularIRPlan(
        schema_version="dataflow.sdk_tabular_ir.v1",
        modality=modality,
        numbered_rules=numbered,
        inputs=input_contracts,
        nodes=nodes,
        outputs=[
            {
                "artifact": output_name,
                "format": "workbook" if modality == "workbook" else "csv",
                **({"ordered_columns": ordered_output_columns} if ordered_output_columns else {}),
            }
        ],
        hard_constraints=[
            "Execute numbered public rules in dependency order unless a rewrite is proven semantics-preserving.",
            "Preserve row grain, null semantics, column lifecycle, and ordering effects across lowering.",
            "Never invent join keys, deduplication, aggregation, or output values without public evidence.",
            "Gold answers, evaluator code, task IDs, and hidden artifacts are outside the planner boundary.",
        ],
        unresolved_ambiguities=ambiguities,
        policy={
            "source": "public_task_and_public_profile_only",
            "semantic_rewrite_default": "disabled",
            "correctness_priority": "semantic_equivalence_before_runtime_cost",
        },
    )
    return plan.to_dict()


def required_operation_sequence(tabular_ir: dict[str, Any] | None) -> list[str]:
    result: list[str] = []
    raw = tabular_ir if isinstance(tabular_ir, dict) else {}
    for node in raw.get("nodes") or []:
        if not isinstance(node, dict):
            continue
        if str(node.get("confidence") or "high") != "high":
            continue
        primary = str(node.get("primary_operation") or "").strip()
        if primary and primary != "transform":
            result.append(primary)
    return result
