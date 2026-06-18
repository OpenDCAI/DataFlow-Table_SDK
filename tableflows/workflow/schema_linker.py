from __future__ import annotations

import difflib
import itertools
import re
from pathlib import Path
from typing import Any

import pandas as pd

from tableflows.contracts import JoinKeyCandidateReport, SchemaLink, SchemaLinkCandidate, SchemaLinkReport, SchemaPhraseLink


def normalize_name(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", value.lower()).strip("_")


def column_entries(profiles: list[dict[str, Any]]) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for profile in profiles:
        rows = int(profile.get("rows") or 0)
        for col in profile.get("columns", []):
            unique = int(col.get("unique") or 0)
            entries.append(
                {
                    "table": str(profile.get("file") or ""),
                    "column": str(col.get("name") or ""),
                    "dtype": str(col.get("dtype") or ""),
                    "rows": rows,
                    "unique": unique,
                    "unique_ratio": unique / rows if rows else 0.0,
                }
            )
    return entries


def extract_phrases(task_text: str, profiles: list[dict[str, Any]]) -> list[str]:
    known = {str(col.get("name")) for profile in profiles for col in profile.get("columns", []) if col.get("name")}
    phrases = set()
    for col in known:
        if col and col.lower() in task_text.lower():
            phrases.add(col)
    for quoted in re.findall(r"'([^']+)'", task_text):
        phrases.add(quoted)
    for match in re.finditer(r"\b(?:by|on|field|column|columns?|based on|according to)\s+([A-Za-z0-9_. ]{2,80})", task_text, re.I):
        text = match.group(1).strip(" .,:;")
        if text:
            phrases.add(text)
    return sorted(phrases)


def candidate_score(phrase: str, entry: dict[str, Any]) -> tuple[float, dict[str, Any], str]:
    phrase_norm = normalize_name(phrase)
    col_norm = normalize_name(entry["column"])
    table_norm = normalize_name(entry["table"])
    exact = phrase_norm == col_norm
    contains = bool(phrase_norm and (phrase_norm in col_norm or col_norm in phrase_norm))
    fuzzy = difflib.SequenceMatcher(None, phrase_norm, col_norm).ratio() if phrase_norm or col_norm else 0.0
    table_bonus = 0.08 if table_norm and table_norm in phrase_norm else 0.0
    score = (1.0 if exact else 0.0) + (0.35 if contains and not exact else 0.0) + 0.55 * fuzzy + table_bonus
    score = min(score, 1.0)
    evidence = {
        "exact_column_name_match": exact,
        "contains_match": contains,
        "fuzzy_ratio": fuzzy,
        "dtype": entry.get("dtype"),
        "unique_ratio": entry.get("unique_ratio"),
    }
    reason = "exact" if exact else "contains" if contains else "fuzzy"
    return score, evidence, reason


def schema_link_report(task_text: str, profiles: list[dict[str, Any]], *, top_k: int = 5) -> SchemaLinkReport:
    entries = column_entries(profiles)
    phrase_links: list[SchemaPhraseLink] = []
    links: list[SchemaLink] = []
    ambiguous = 0
    unresolved: list[str] = []
    for phrase in extract_phrases(task_text, profiles):
        scored = []
        for entry in entries:
            score, evidence, reason = candidate_score(phrase, entry)
            if score >= 0.35:
                scored.append(
                    SchemaLinkCandidate(
                        table=entry["table"],
                        column=entry["column"],
                        score=score,
                        evidence=evidence,
                        reason=reason,
                    )
                )
        scored.sort(key=lambda item: item.score, reverse=True)
        selected = scored[:top_k]
        is_ambiguous = len(selected) > 1 and (selected[0].score - selected[1].score) < 0.12
        ambiguous += int(is_ambiguous)
        if selected:
            selected[0].ambiguity_flag = is_ambiguous
            links.append(
                SchemaLink(
                    source_text=phrase,
                    artifact=selected[0].table,
                    column=selected[0].column,
                    confidence=selected[0].score,
                    evidence=selected[0].evidence,
                    reason=selected[0].reason,
                    ambiguity_flag=is_ambiguous,
                )
            )
        else:
            unresolved.append(phrase)
        phrase_links.append(SchemaPhraseLink(phrase=phrase, candidates=selected, ambiguity_flag=is_ambiguous))
    return SchemaLinkReport(
        links=links,
        phrase_links=phrase_links,
        join_key_candidates=[],
        unresolved_mentions=unresolved,
        confidence=sum(link.confidence for link in links) / len(links) if links else 0.0,
        ambiguity_rate=ambiguous / len(phrase_links) if phrase_links else 0.0,
    )


def _read_csv_public(dataset_root: Path, task_id: str, filename: str) -> pd.DataFrame | None:
    path = dataset_root / task_id / "raw" / filename
    if not path.is_file():
        return None
    try:
        return pd.read_csv(path)
    except Exception:
        return None


def join_key_candidate_reports(dataset_root: Path, task_id: str, profiles: list[dict[str, Any]]) -> list[JoinKeyCandidateReport]:
    reports: list[JoinKeyCandidateReport] = []
    files = [str(profile.get("file") or "") for profile in profiles]
    frames = {name: _read_csv_public(dataset_root, task_id, name) for name in files}
    for left, right in itertools.combinations(files, 2):
        ldf = frames.get(left)
        rdf = frames.get(right)
        if ldf is None or rdf is None:
            continue
        pairs = []
        for lcol in ldf.columns:
            for rcol in rdf.columns:
                lname = normalize_name(str(lcol))
                rname = normalize_name(str(rcol))
                if lname != rname and difflib.SequenceMatcher(None, lname, rname).ratio() < 0.82:
                    continue
                lvals = set(ldf[lcol].dropna().astype(str).head(5000))
                rvals = set(rdf[rcol].dropna().astype(str).head(5000))
                if not lvals or not rvals:
                    continue
                overlap = len(lvals & rvals) / max(min(len(lvals), len(rvals)), 1)
                if overlap < 0.1:
                    continue
                left_unique = ldf[lcol].nunique(dropna=True) == len(ldf[lcol].dropna())
                right_unique = rdf[rcol].nunique(dropna=True) == len(rdf[rcol].dropna())
                if left_unique and right_unique:
                    cardinality = "one_to_one"
                elif left_unique:
                    cardinality = "one_to_many"
                elif right_unique:
                    cardinality = "many_to_one"
                else:
                    cardinality = "many_to_many"
                pairs.append(
                    {
                        "left_column": str(lcol),
                        "right_column": str(rcol),
                        "value_overlap_ratio": overlap,
                        "left_uniqueness": bool(left_unique),
                        "right_uniqueness": bool(right_unique),
                        "inferred_cardinality": cardinality,
                    }
                )
        pairs.sort(key=lambda item: item["value_overlap_ratio"], reverse=True)
        if pairs:
            reports.append(
                JoinKeyCandidateReport(
                    left_table=left,
                    right_table=right,
                    candidate_key_pairs=pairs[:5],
                    inferred_cardinality=str(pairs[0]["inferred_cardinality"]),
                    ambiguity_flag=len(pairs) > 1 and (pairs[0]["value_overlap_ratio"] - pairs[1]["value_overlap_ratio"]) < 0.05,
                )
            )
    return reports

