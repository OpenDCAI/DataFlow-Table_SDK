from __future__ import annotations

import json
import os
import re
import ast
from pathlib import Path
from typing import Any

from ..hygiene.code.loader import namespace
from .semantic_merge_checks import check_public_single_key_merge_uses_extra_keys
from .semantic_risk import SemanticRiskReport, _add_block
from .evidence_policy import (
    EvidenceClaim,
    EvidencePhase,
    EvidenceSource,
    annotate_issue,
)


def review_pre_final_lesson_guard(
    *,
    script_path: str | Path,
    task_objective: str,
    raw_paths: list[str | Path] | None,
    experience_replay_summary: dict[str, Any],
) -> dict[str, Any]:
    """Run old lesson matchers as shadow diagnostics.

    Lesson selection and the detectors below are heuristic. They can be useful
    when auditing a completed run, but selecting a lesson does not turn a
    regular expression into proof of task meaning. Consequently this report
    cannot block sandbox execution or inject repair instructions by default.
    """

    selected_lesson_ids = _selected_lesson_ids(experience_replay_summary)
    report = {
        "schema_version": "dataflow.sdk_pre_final_lesson_guard.v1",
        "valid": True,
        "issues": [],
        "shadow_diagnostics": [],
        "selected_lesson_ids": sorted(selected_lesson_ids),
        "policy": "lesson matchers are non-authoritative shadow evidence",
    }
    if _env_flag("DF_PROCESSING_SDK_DISABLE_PRE_FINAL_LESSON_GUARD"):
        report["disabled"] = True
        return report

    script = Path(script_path)
    if not script.exists():
        return report
    text = script.read_text(encoding="utf-8", errors="ignore")
    issues: list[dict[str, Any]] = []
    if "csv_pivot_metric_preservation" in selected_lesson_ids:
        issues.extend(
            _multi_metric_pivot_issues(
                code=text,
                task_objective=task_objective,
                raw_paths=raw_paths or [],
            )
        )
    if "csv_explicit_join_key_contract" in selected_lesson_ids:
        issues.extend(
            _public_single_key_merge_issues(
                code=text,
                task_objective=task_objective,
            )
        )
        issues.extend(
            _public_single_key_post_merge_filter_issues(
                code=text,
                task_objective=task_objective,
            )
        )
    if "csv_left_retention_join_policy" in selected_lesson_ids:
        issues.extend(
            _left_retention_inner_merge_issues(
                code=text,
                task_objective=task_objective,
            )
        )
    if "csv_public_rule_table_ledger" in selected_lesson_ids:
        issues.extend(
            _public_rule_table_input_issues(
                code=text,
                task_objective=task_objective,
            )
        )

    report["shadow_diagnostics"] = [
        annotate_issue(
            issue,
            EvidenceClaim(
                code=str(issue.get("code") or "lesson_hypothesis"),
                source=EvidenceSource.HEURISTIC_HYPOTHESIS,
                phase=EvidencePhase.PRE_EXECUTION,
                failed=True,
                message=str(issue.get("message") or ""),
            ),
        )
        for issue in issues
    ]
    report["legacy_detected_issue_count"] = len(issues)
    return report


def _selected_lesson_ids(summary: dict[str, Any]) -> set[str]:
    if not isinstance(summary, dict):
        return set()
    ids: set[str] = {
        str(item).strip()
        for item in summary.get("selected_lesson_ids", []) or []
        if str(item).strip()
    }
    recall = summary.get("lesson_recall") if isinstance(summary.get("lesson_recall"), dict) else {}
    for field in ("apply_now_ids", "minimal_applicable_lesson_ids", "eligible_candidate_ids"):
        ids.update(str(item).strip() for item in recall.get(field, []) or [] if str(item).strip())
    return ids


def _multi_metric_pivot_issues(
    *,
    code: str,
    task_objective: str,
    raw_paths: list[str | Path],
) -> list[dict[str, Any]]:
    detector = namespace().get("_detect_multi_metric_groupby_pivot_drops_non_pivot_metrics")
    if not callable(detector):
        return []
    try:
        detected = detector(code, task_objective, raw_paths)
    except Exception:
        return []
    issues: list[dict[str, Any]] = []
    for item in detected or []:
        code_value = str(getattr(item, "code", "") or "")
        if code_value != "multi_metric_groupby_pivot_drops_non_pivot_metrics":
            continue
        evidence_text = str(getattr(item, "evidence", "") or "")
        issues.append(
            {
                "code": code_value,
                "source": "pre_final_lesson_guard",
                "severity": "blocking",
                "lesson_id": "csv_pivot_metric_preservation",
                "repair_scope": "pivot_block",
                "message": str(getattr(item, "message", "") or ""),
                "recommendation": str(getattr(item, "recommendation", "") or ""),
                "evidence": _compact_evidence(evidence_text),
                "runtime_action": "block_current_attempt_and_request_bounded_online_repair",
            }
        )
    return issues


def _public_single_key_post_merge_filter_issues(*, code: str, task_objective: str) -> list[dict[str, Any]]:
    public_keys = _public_single_join_keys(task_objective)
    if not public_keys:
        return []
    lines = code.splitlines()
    issues: list[dict[str, Any]] = []
    for public_key in public_keys:
        normalized_public = _normalize_column(public_key)
        for index, line in enumerate(lines):
            if ".merge(" not in line:
                continue
            window = "\n".join(lines[index : min(len(lines), index + 35)])
            if normalized_public not in _merge_on_columns(window):
                continue
            equality = _same_logical_column_equality(window, normalized_public)
            if not equality:
                continue
            issues.append(
                {
                    "code": "public_single_key_merge_reintroduced_extra_key_filter",
                    "source": "pre_final_lesson_guard",
                    "severity": "blocking",
                    "lesson_id": "csv_explicit_join_key_contract",
                    "repair_scope": "join_key_binding",
                    "message": (
                        "The script first uses the public single join key, but then filters merged rows by an "
                        "extra same-name payload column. This reintroduces the unsupported extra join key."
                    ),
                    "recommendation": (
                        "Remove the post-merge same-column equality filter and keep the merge semantics bound to "
                        "the public single key, or stop if public evidence is insufficient."
                    ),
                    "evidence": json.dumps(
                        {
                            "public_key": public_key,
                            "extra_filter_columns": equality,
                            "merge_line": index + 1,
                        },
                        ensure_ascii=False,
                    ),
                    "runtime_action": "block_current_attempt_and_request_bounded_online_repair",
                }
            )
            return issues
    return issues


def _left_retention_inner_merge_issues(*, code: str, task_objective: str) -> list[dict[str, Any]]:
    task_lower = (task_objective or "").lower()
    if not code or ".merge" not in code and "pd.merge" not in code:
        return []
    if not re.search(
        r"\b(?:retain(?:ing)?|preserve|keep(?:ing)?)\s+all\s+(?:rows|records)\s+from\s+(?:input\d+|left|current\s+result|result)",
        task_lower,
    ):
        return []
    if re.search(
        r"\b(?:only\s+matched|matched\s+rows\s+only|only\s+matching|keep\s+only\s+matching|drop\s+unmatched|intersection|inner\s+join)\b",
        task_lower,
    ):
        return []
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []
    spans: list[dict[str, Any]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not _is_merge_call(node):
            continue
        how_value = _merge_how_value(node)
        if how_value not in {"inner", ""}:
            continue
        source = ast.get_source_segment(code, node) or ""
        if _is_public_range_candidate_merge(task_lower=task_lower, merge_source=source):
            continue
        spans.append(
            {
                "line": getattr(node, "lineno", None),
                "how": how_value or "implicit_inner_default",
                "left_symbol": _merge_left_symbol(node) or "",
                "merge_keys": sorted(_merge_on_columns(source)),
            }
        )
    if not spans:
        return []
    return [
        {
            "code": "left_retention_lesson_blocks_inner_or_implicit_inner_merge",
            "source": "pre_final_lesson_guard",
            "severity": "blocking",
            "lesson_id": "csv_left_retention_join_policy",
            "repair_scope": "join_cardinality",
            "message": (
                "The selected left-retention lesson requires preserved-left/current-result merges to avoid "
                "inner semantics unless the public task explicitly says to keep only matched rows."
            ),
            "recommendation": (
                "Bind the retained table as the left side and use how='left' for that merge, then assert "
                "len(after) >= len(before) before later explicit filters/appends."
            ),
            "evidence": json.dumps({"merge_spans": spans[:5]}, ensure_ascii=False),
            "runtime_action": "block_current_attempt_and_request_bounded_online_repair",
        }
    ]


def _is_public_range_candidate_merge(*, task_lower: str, merge_source: str) -> bool:
    """Allow temporary cartesian candidate generation for public fuzzy/range joins.

    A common safe implementation for "id differs within +/-k" joins is to
    create a temporary ``__tmp_key`` on both sides, cross-join candidates, then
    filter by absolute distance before a final left-preserving merge. That
    intermediate candidate merge is intentionally inner/implicit-inner and
    should not be confused with the business merge protected by the
    left-retention lesson.
    """
    if not merge_source or "__tmp" not in merge_source.lower():
        return False
    merge_keys = {_normalize_column(column) for column in _merge_on_columns(merge_source)}
    if not merge_keys or not all("tmp" in key for key in merge_keys):
        return False
    return re.search(
        r"\b(?:within|range|differ|difference|diff|absolute|abs|closest|nearest|fuzzy|tolerance|allow(?:ing)?\s+\w+\s+values?\s+to\s+differ|[±卤])\b",
        task_lower,
    ) is not None


def _public_rule_table_input_issues(*, code: str, task_objective: str) -> list[dict[str, Any]]:
    required = _public_rule_table_inputs(task_objective)
    if not required:
        return []
    loaded = _read_csv_inputs(code)
    missing = sorted(name for name in required if name.lower() not in loaded)
    if not missing:
        return []
    return [
        {
            "code": "rule_table_input_not_loaded",
            "source": "pre_final_lesson_guard",
            "severity": "blocking",
            "lesson_id": "csv_public_rule_table_ledger",
            "repair_scope": "rule_table_binding",
            "message": (
                "The selected public rule-table lesson requires every input named as a merge/sort/format "
                "rule table to be loaded before finalization."
            ),
            "recommendation": (
                "Read the missing rule table input(s), build a rule-table ledger from their public columns, "
                "and drive only the affected merge/format/sort block from those rows."
            ),
            "evidence": json.dumps(
                {
                    "required_rule_table_inputs": sorted(required),
                    "loaded_read_csv_inputs": sorted(loaded),
                    "missing_inputs": missing,
                },
                ensure_ascii=False,
            ),
            "runtime_action": "block_current_attempt_and_request_bounded_online_repair",
        }
    ]


def _public_rule_table_inputs(task_objective: str) -> set[str]:
    text = task_objective or ""
    required: set[str] = set()
    patterns = [
        r"(?:merge|merging|sort|sorting|format|formatting)\s+rules?\s+(?:provided\s+)?in\s+(input\d+\.csv)",
        r"according\s+to\s+the\s+(?:merge|merging|sort|sorting|format|formatting)\s+rules?\s+provided\s+in\s+(input\d+\.csv)",
        r"(input\d+\.csv)\s+(?:provides|contains|defines)\s+(?:merge|merging|sort|sorting|format|formatting)\s+rules?",
    ]
    for pattern in patterns:
        for match in re.finditer(pattern, text, flags=re.IGNORECASE):
            required.add(match.group(1).lower())
    return required


def _read_csv_inputs(code: str) -> set[str]:
    loaded: set[str] = set()
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return loaded
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (
            isinstance(func, ast.Attribute)
            and func.attr == "read_csv"
            and isinstance(func.value, ast.Name)
            and func.value.id == "pd"
        ):
            continue
        if not node.args:
            continue
        path = _literal_path_from_ast(node.args[0])
        if path:
            loaded.add(Path(path).name.lower())
    return loaded


def _literal_path_from_ast(node: ast.AST) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        literal_parts = [part.value for part in node.values if isinstance(part, ast.Constant) and isinstance(part.value, str)]
        return "".join(literal_parts)
    if isinstance(node, ast.Call):
        # Common pattern: os.path.join(input_dir, "input5.csv")
        for arg in reversed(node.args):
            value = _literal_path_from_ast(arg)
            if value:
                return value
    return ""


def _public_single_key_merge_issues(*, code: str, task_objective: str) -> list[dict[str, Any]]:
    report = SemanticRiskReport()
    try:
        check_public_single_key_merge_uses_extra_keys(
            task_objective=task_objective,
            script_text=code,
            output_df=None,
            executable_script_path=None,
            report=report,
            add_block=_add_block,
        )
    except Exception:
        return []
    issues: list[dict[str, Any]] = []
    for item in report.blocking_issues:
        if item.code != "public_single_key_merge_uses_extra_keys":
            continue
        issues.append(
            {
                "code": item.code,
                "source": "pre_final_lesson_guard",
                "severity": "blocking",
                "lesson_id": "csv_explicit_join_key_contract",
                "repair_scope": "join_key_binding",
                "message": item.message,
                "recommendation": item.repair_hint,
                "evidence": _compact_evidence(item.evidence),
                "runtime_action": "block_current_attempt_and_request_bounded_online_repair",
            }
        )
    return issues


def _is_merge_call(node: ast.Call) -> bool:
    func = node.func
    if isinstance(func, ast.Attribute) and func.attr == "merge":
        return True
    return (
        isinstance(func, ast.Attribute)
        and isinstance(func.value, ast.Name)
        and func.value.id == "pd"
        and func.attr == "merge"
    )


def _merge_how_value(node: ast.Call) -> str:
    for keyword in node.keywords:
        if keyword.arg == "how" and isinstance(keyword.value, ast.Constant):
            return str(keyword.value.value or "").strip().lower()
    return ""


def _merge_left_symbol(node: ast.Call) -> str | None:
    func = node.func
    if isinstance(func, ast.Attribute) and func.attr == "merge":
        if isinstance(func.value, ast.Name):
            if func.value.id != "pd":
                return func.value.id
            if node.args and isinstance(node.args[0], ast.Name):
                return node.args[0].id
    return None


def _compact_evidence(text: str, *, max_chars: int = 2200) -> str:
    if len(text) <= max_chars:
        return text
    try:
        payload = json.loads(text)
    except Exception:
        return text[:max_chars] + "...[truncated]"
    replacements = payload.get("replacements")
    if isinstance(replacements, list):
        payload["replacements"] = replacements[:3]
    compact = json.dumps(payload, ensure_ascii=False, default=str)
    if len(compact) <= max_chars:
        return compact
    return compact[:max_chars] + "...[truncated]"


def _public_single_join_keys(task_objective: str) -> list[str]:
    keys: list[str] = []
    for match in re.finditer(
        r"\b(?:join(?:ing)?|merge|merging)\s+on\s+the\s+([A-Za-z_][A-Za-z0-9_. ]{0,80}?)\s+field\b",
        task_objective,
        flags=re.IGNORECASE,
    ):
        key = match.group(1).strip(" '\"`")
        if key and not re.search(r"\b(?:and|,)\b", key, flags=re.IGNORECASE):
            keys.append(key)
    return sorted(set(keys))


def _merge_on_columns(text: str) -> set[str]:
    columns: set[str] = set()
    for match in re.finditer(r"\bon\s*=\s*['\"]([^'\"]+)['\"]", text):
        columns.add(_normalize_column(match.group(1)))
    for match in re.finditer(r"\bon\s*=\s*\[([^\]]+)\]", text, flags=re.DOTALL):
        for column in re.findall(r"['\"]([^'\"]+)['\"]", match.group(1)):
            columns.add(_normalize_column(column))
    return columns


def _same_logical_column_equality(text: str, normalized_public_key: str) -> list[dict[str, str]]:
    matches: list[dict[str, str]] = []
    pattern = re.compile(
        r"\[\s*['\"](?P<left>[A-Za-z_][A-Za-z0-9_]*)['\"]\s*\]\s*==\s*"
        r"[^#\n]{0,80}?\[\s*['\"](?P<right>[A-Za-z_][A-Za-z0-9_]*)['\"]\s*\]"
    )
    for match in pattern.finditer(text):
        left = match.group("left")
        right = match.group("right")
        normalized_left = _normalize_column(left)
        normalized_right = _normalize_column(right)
        if normalized_left == normalized_public_key or normalized_right == normalized_public_key:
            continue
        if _logical_base_column(normalized_left) != _logical_base_column(normalized_right):
            continue
        matches.append({"left": left, "right": right})
    return matches


def _logical_base_column(column: str) -> str:
    text = column
    for prefix in ("r5_", "right_", "rhs_", "summary_", "joined_", "merge_"):
        if text.startswith(prefix):
            text = text[len(prefix) :]
    for suffix in ("_x", "_y", "_left", "_right", "_rhs", "_lhs"):
        if text.endswith(suffix):
            text = text[: -len(suffix)]
    return text


def _normalize_column(column: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(column or "").strip().lower()).strip("_")


def _env_flag(name: str) -> bool:
    return str(os.getenv(name) or "").strip().lower() in {"1", "true", "yes", "on"}
