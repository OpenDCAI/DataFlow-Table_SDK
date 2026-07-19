from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from openpyxl import load_workbook
from openpyxl.utils import range_boundaries


VOWELS = "AEIOU"


def review_workbook_word_pair_evidence(
    *,
    task_objective: str,
    raw_workbook: str | Path | None,
    output_workbook: str | Path | None,
    target_ranges: list[tuple[str, str]],
) -> dict[str, Any]:
    """Public-only semantic check for workbook word-pair generation tasks.

    The checker is intentionally narrow and evidence-gated. It only blocks when
    the public task text describes the S-to-vowel word-pair operation and a
    source word column can be inferred from the public workbook.
    """

    report: dict[str, Any] = {
        "schema_version": "dataflow.sdk_workbook_word_pair_evidence.v1",
        "applies": _applies_to_task(task_objective),
        "valid": True,
        "blocking_issues": [],
        "warnings": [],
        "evidence": {},
    }
    if not report["applies"]:
        return report
    if not raw_workbook or not output_workbook or not target_ranges:
        report["warnings"].append(
            {
                "code": "word_pair_missing_workbook_or_target_range",
                "message": "Word-pair task detected, but raw/output workbook or public target range is unavailable.",
            }
        )
        return report

    raw_path = Path(raw_workbook)
    output_path = Path(output_workbook)
    try:
        raw_wb = load_workbook(raw_path, data_only=True, read_only=False)
        output_wb = load_workbook(output_path, data_only=True, read_only=False)
    except Exception as exc:
        report["valid"] = False
        report["blocking_issues"].append(
            {
                "code": "word_pair_workbook_unreadable",
                "message": f"Could not read workbook word-pair evidence: {type(exc).__name__}: {exc}",
            }
        )
        return report

    sheet_name, target_range = _first_two_column_target_range(target_ranges)
    if not sheet_name or not target_range:
        report["warnings"].append(
            {
                "code": "word_pair_target_range_not_two_columns",
                "message": "Word-pair checker requires a two-column public target range.",
                "evidence": [f"{sheet}!{rng}" for sheet, rng in target_ranges],
            }
        )
        return report
    if sheet_name not in raw_wb.sheetnames or sheet_name not in output_wb.sheetnames:
        report["valid"] = False
        report["blocking_issues"].append(
            {
                "code": "word_pair_target_sheet_missing",
                "message": "The public target sheet is missing in raw or output workbook.",
                "evidence": {"target_sheet": sheet_name},
            }
        )
        return report

    try:
        min_col, min_row, max_col, max_row = range_boundaries(target_range)
    except ValueError:
        report["warnings"].append(
            {
                "code": "word_pair_target_range_unparseable",
                "message": "Could not parse the public target range for word-pair validation.",
                "evidence": target_range,
            }
        )
        return report

    raw_ws = raw_wb[sheet_name]
    output_ws = output_wb[sheet_name]
    target_cells = {
        (row_idx, col_idx)
        for row_idx in range(min_row, max_row + 1)
        for col_idx in range(min_col, max_col + 1)
    }
    source = _infer_source_words(raw_ws, excluded_cells=target_cells)
    output_pairs = _read_output_pairs(output_ws, min_row=min_row, max_row=max_row, min_col=min_col)
    report["evidence"] = {
        "target_range": f"{sheet_name}!{target_range}",
        "target_rows": max_row - min_row + 1,
        "source_column": source.get("column_letter", ""),
        "source_word_count": source.get("word_count", 0),
        "expected_pair_count": len(source.get("expected_pairs", [])),
        "output_pair_count": len(output_pairs),
    }

    expected_pairs = source.get("expected_pairs", [])
    if not expected_pairs:
        report["warnings"].append(
            {
                "code": "word_pair_no_public_source_candidates",
                "message": "No public source column with S-to-vowel candidate pairs was inferred; checker is advisory.",
                "evidence": source,
            }
        )
        return report

    expected_set = set(expected_pairs)
    output_set = set(output_pairs)
    invalid_pairs = [pair for pair in output_pairs if not _is_valid_s_to_vowel_pair(*pair)]
    missing_pairs = sorted(expected_set - output_set, key=_pair_sort_key)
    extra_pairs = sorted(output_set - expected_set, key=_pair_sort_key)
    sorted_output = sorted(output_pairs, key=_pair_sort_key)

    if invalid_pairs:
        _add_block(
            report,
            "word_pair_invalid_pair_definition",
            "Output contains word pairs that do not satisfy same-length S-to-same-vowel replacement.",
            {"sample_invalid_pairs": invalid_pairs[:10]},
        )
    if missing_pairs or extra_pairs:
        _add_block(
            report,
            "word_pair_public_candidate_set_mismatch",
            "Output target range does not match the word-pair set derived from the public source words.",
            {
                "missing_pair_count": len(missing_pairs),
                "extra_pair_count": len(extra_pairs),
                "sample_missing_pairs": missing_pairs[:10],
                "sample_extra_pairs": extra_pairs[:10],
            },
        )
    if output_pairs != sorted_output:
        _add_block(
            report,
            "word_pair_sort_order_mismatch",
            "Output word pairs are not sorted case-insensitively by the two-column result range.",
            {
                "first_output_pairs": output_pairs[:5],
                "first_sorted_pairs": sorted_output[:5],
            },
        )
    if _mentions_no_headers(task_objective) and _looks_like_header(output_pairs[:1]):
        _add_block(
            report,
            "word_pair_header_leak",
            "Task says no headers, but the first output row looks like a header.",
            {"first_output_row": output_pairs[:1]},
        )

    report["valid"] = not report["blocking_issues"]
    return report


def _applies_to_task(task_objective: str) -> bool:
    text = (task_objective or "").lower()
    required = ["pair", "word", "same length", "vowel"]
    if not all(item in text for item in required):
        return False
    return (
        "replaced by the same vowel" in text
        or "same vowel" in text and ("non-" in text or "non " in text)
        or "all instances" in text and "vowel" in text
    )


def _mentions_no_headers(task_objective: str) -> bool:
    text = (task_objective or "").lower()
    return "no header" in text or "no headers" in text or "without header" in text


def _first_two_column_target_range(target_ranges: list[tuple[str, str]]) -> tuple[str, str]:
    for sheet_name, a1_range in target_ranges:
        try:
            min_col, _min_row, max_col, _max_row = range_boundaries(a1_range)
        except ValueError:
            continue
        if sheet_name and max_col - min_col + 1 == 2:
            return sheet_name, a1_range
    return "", ""


def _infer_source_words(ws: Any, *, excluded_cells: set[tuple[int, int]]) -> dict[str, Any]:
    best: dict[str, Any] = {"word_count": 0, "expected_pairs": []}
    max_row = min(int(ws.max_row or 0), 20000)
    max_col = min(int(ws.max_column or 0), 80)
    for col_idx in range(1, max_col + 1):
        words: list[str] = []
        for row_idx in range(1, max_row + 1):
            if (row_idx, col_idx) in excluded_cells:
                continue
            word = _normalize_word(ws.cell(row=row_idx, column=col_idx).value)
            if word:
                words.append(word)
        unique_words = sorted(set(words))
        if len(unique_words) < 4:
            continue
        expected = _expected_pairs(unique_words)
        signature_like_ratio = _signature_like_ratio(unique_words)
        candidate = {
            "column_index": col_idx,
            "column_letter": ws.cell(row=1, column=col_idx).column_letter,
            "word_count": len(unique_words),
            "expected_pairs": expected,
            "signature_like_ratio": signature_like_ratio,
        }
        if _source_score(candidate) > _source_score(best):
            best = candidate
    return best


def _source_score(candidate: dict[str, Any]) -> tuple[int, int, int]:
    signature_penalty = 0 if float(candidate.get("signature_like_ratio") or 0.0) >= 0.8 else 1
    return (signature_penalty, len(candidate.get("expected_pairs") or []), int(candidate.get("word_count") or 0))


def _expected_pairs(words: list[str]) -> list[tuple[str, str]]:
    word_set = set(words)
    pairs: set[tuple[str, str]] = set()
    for word in words:
        if "S" not in word:
            continue
        for vowel in VOWELS:
            partner = word.replace("S", vowel)
            if partner != word and partner in word_set:
                pairs.add((word, partner))
    return sorted(pairs, key=_pair_sort_key)


def _read_output_pairs(ws: Any, *, min_row: int, max_row: int, min_col: int) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for row_idx in range(min_row, max_row + 1):
        left = _normalize_word(ws.cell(row=row_idx, column=min_col).value)
        right = _normalize_word(ws.cell(row=row_idx, column=min_col + 1).value)
        if not left and not right:
            continue
        pairs.append((left, right))
    return pairs


def _normalize_word(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).strip().upper()
    if not text or not re.fullmatch(r"[A-Z]+", text):
        return ""
    return text


def _signature_like_ratio(words: list[str]) -> float:
    checked = [word for word in words if len(word) >= 4]
    if not checked:
        return 0.0
    signature_like = sum(1 for word in checked if word == "".join(sorted(word)))
    return signature_like / len(checked)


def _is_valid_s_to_vowel_pair(left: str, right: str) -> bool:
    if not left or not right or len(left) != len(right):
        return False
    for s_word, vowel_word in ((left, right), (right, left)):
        changed_vowels: set[str] = set()
        valid = True
        changed = False
        for src, dst in zip(s_word, vowel_word, strict=True):
            if src == "S":
                if dst not in VOWELS:
                    valid = False
                    break
                changed = True
                changed_vowels.add(dst)
            elif src != dst:
                valid = False
                break
        if valid and changed and len(changed_vowels) == 1:
            return True
    return False


def _looks_like_header(rows: list[tuple[str, str]]) -> bool:
    if not rows:
        return False
    left, right = rows[0]
    header_terms = {"WORD", "WORDS", "PAIR", "PAIRS", "SOURCE", "TARGET", "LEFT", "RIGHT"}
    return left in header_terms or right in header_terms


def _pair_sort_key(pair: tuple[str, str]) -> tuple[str, str]:
    return (pair[0].casefold(), pair[1].casefold())


def _add_block(report: dict[str, Any], code: str, message: str, evidence: dict[str, Any]) -> None:
    report["blocking_issues"].append(
        {
            "code": code,
            "message": message,
            "evidence": evidence,
            "repair_hint": "Regenerate or repair only the target two-column word-pair range from public source words; preserve workbook outside the target range.",
        }
    )
