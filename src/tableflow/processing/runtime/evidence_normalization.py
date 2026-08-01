from __future__ import annotations

import re
from typing import Iterable


_PUBLIC_EVIDENCE_ALIAS_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "requested output columns",
        (
            "requested output columns",
            "exact output columns",
            "final output columns",
            "output columns",
            "public column order",
            "final columns",
        ),
    ),
    (
        "output schema",
        (
            "output schema",
            "final output schema",
            "final schema",
            "schema order",
            "column order",
            "requested schema",
            "requested output columns",
        ),
    ),
    (
        "left table",
        (
            "left table",
            "left input",
            "left input table",
            "source table",
            "primary table",
        ),
    ),
    (
        "right table",
        (
            "right table",
            "right input",
            "right input table",
            "lookup table",
            "reference table",
        ),
    ),
    (
        "candidate join keys",
        (
            "candidate join keys",
            "candidate join key",
            "join key candidates",
            "join keys",
            "left right keys",
            "matched keys",
        ),
    ),
    (
        "group keys",
        (
            "group keys",
            "group key",
            "groupby keys",
            "group by keys",
            "aggregation grain",
        ),
    ),
    (
        "aggregation functions",
        (
            "aggregation functions",
            "aggregation function",
            "aggregate functions",
            "agg functions",
            "named aggregations",
            "aggregate metrics",
        ),
    ),
    (
        "target range",
        (
            "target range",
            "target cell",
            "target cells",
            "answer range",
            "answer cells",
            "output range",
            "target sheet range",
        ),
    ),
    (
        "formula cells",
        (
            "formula cells",
            "formula cell",
            "source formula cells",
            "workbook formula",
            "excel formula",
        ),
    ),
    (
        "criteria cells",
        (
            "criteria cells",
            "criteria cell",
            "lookup criteria",
            "condition cells",
        ),
    ),
    (
        "value columns",
        (
            "value columns",
            "value column",
            "payload column",
            "payload columns",
            "metric columns",
        ),
    ),
    (
        "public transform rules",
        (
            "public transform rules",
            "transformation rules",
            "standardization rules",
            "mapping rules",
            "conversion rules",
            "public mapping rules",
            "public standardization rules",
        ),
    ),
    (
        "rule table schema",
        (
            "rule table schema",
            "public rule table",
            "public rule-table",
            "merge rule table",
            "sorting rule table",
            "sort rule table",
            "format template table",
            "operation rule table",
            "rule table columns",
        ),
    ),
    (
        "unreferenced input candidates",
        (
            "unreferenced input candidates",
            "unused input candidates",
            "extra input candidates",
            "inputs not referenced by public rules",
            "unreferenced extra inputs",
        ),
    ),
)

def normalize_public_evidence(text: str) -> str:
    return _normalize(text)


def expand_public_evidence(items: Iterable[str]) -> set[str]:
    expanded: set[str] = set()
    for item in items:
        normalized = _normalize(item)
        if not normalized:
            continue
        expanded.add(normalized)
        canonical = _ALIAS_TO_CANONICAL.get(normalized)
        if canonical:
            expanded.add(_normalize(canonical))
    return expanded


def missing_public_evidence(required: Iterable[str], evidence: Iterable[str]) -> tuple[str, ...]:
    expanded_evidence = expand_public_evidence(evidence)
    missing: list[str] = []
    for item in required:
        normalized = _normalize(item)
        canonical = _ALIAS_TO_CANONICAL.get(normalized)
        accepted = {normalized}
        if canonical:
            accepted.add(_normalize(canonical))
        if not accepted & expanded_evidence:
            missing.append(str(item))
    return tuple(missing)


def public_evidence_alias_manifest() -> dict[str, object]:
    canonical_items = sorted({_normalize(canonical) for canonical, _ in _PUBLIC_EVIDENCE_ALIAS_GROUPS})
    aliases = {
        canonical: sorted(_normalize(alias) for alias in aliases)
        for canonical, aliases in _PUBLIC_EVIDENCE_ALIAS_GROUPS
    }
    return {
        "schema_version": "dataflow.sdk_public_evidence_aliases.v1",
        "canonical_count": len(canonical_items),
        "alias_count": len(_ALIAS_TO_CANONICAL),
        "canonical_items": canonical_items,
        "aliases": aliases,
        "policy": [
            "only explicit public evidence labels are canonicalized",
            "generic terms such as key or column are not sufficient evidence",
            "lesson and skill evidence gates share this alias table",
        ],
    }


def is_known_public_evidence(text: str) -> bool:
    normalized = _normalize(text)
    if not normalized:
        return False
    canonical_items = {_normalize(canonical) for canonical, _ in _PUBLIC_EVIDENCE_ALIAS_GROUPS}
    return normalized in canonical_items or normalized in _ALIAS_TO_CANONICAL


def _normalize(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text).lower()).strip()


_ALIAS_TO_CANONICAL: dict[str, str] = {
    _normalize(alias): canonical
    for canonical, aliases in _PUBLIC_EVIDENCE_ALIAS_GROUPS
    for alias in aliases
}
