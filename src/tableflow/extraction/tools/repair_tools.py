"""Evidence-driven tools used only by the Claude repair agent."""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections import Counter
from decimal import Decimal, InvalidOperation
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence

import pandas as pd
import sqlglot
from claude_agent_sdk import create_sdk_mcp_server, tool
from sqlglot import exp

from tableflow.extraction.config import ExtractionConfig
from tableflow.extraction.core.evidence_quality import (
    join_sample_evidence, normalized_key_expression, sample_key_profile,
)
from tableflow.extraction.core.native_engine import load_native_tables
from tableflow.extraction.core.sql_binding import inspect_sql_bindings
from tableflow.extraction.core.tooling import execute_sql_payload
from tableflow.extraction.tools.core_tools import CoreToolContext


FAILURE_CLASSES = {
    "syntax_or_binding",
    "column_provider_mismatch",
    "missing_output_contract",
    "empty_result",
    "ambiguous_column_binding",
    "weak_join_path",
    "type_mismatch",
    "aggregation_or_order",
    "high_semantic_risk",
    "public_result_violation",
    "semantic_observation",
}


def _ok(payload: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "content": [
            {
                "type": "text",
                "text": json.dumps(payload, ensure_ascii=False, default=str),
            }
        ]
    }


def _err(payload: Dict[str, Any]) -> Dict[str, Any]:
    return {**_ok(payload), "isError": True}


def _tool_payload(response: Dict[str, Any]) -> Dict[str, Any]:
    try:
        content = response.get("content") or []
        parsed = json.loads(str((content[0] or {}).get("text") or "{}"))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _norm(text: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()


def _join_norm(value: Any) -> str:
    if value is None or bool(pd.isna(value)):
        return ""
    text = str(value).strip()
    if not text:
        return ""
    if isinstance(value, str):
        return text
    try:
        numeric = Decimal(text)
    except InvalidOperation:
        return text
    if not numeric.is_finite():
        return text
    return str(int(numeric)) if numeric == numeric.to_integral_value() else str(numeric.normalize())


def _is_key_like(column: str) -> bool:
    normalized = re.sub(r"[^a-z0-9]+", "", str(column).lower())
    return (
        normalized in {"id", "key"}
        or bool(re.fullmatch(r"k\d+", normalized))
        or "id" in normalized
        or "key" in normalized
    )


def _format_join_evidence(
    left_series: pd.Series,
    left_column: str,
    right_series: pd.Series,
    right_column: str,
    left_table: str,
    right_table: str,
) -> Optional[Dict[str, Any]]:
    if not (_is_key_like(left_column) and _is_key_like(right_column)):
        return None
    left = sample_key_profile(left_series, 2000)
    right = sample_key_profile(right_series, 2000)
    measured = join_sample_evidence(left, right, key_like=True)
    coverage = measured['coverage']
    if (coverage['comparison'] != 'normalized_candidate'
            or measured['normalization_ambiguous']
            or measured['normalized_overlap'] < 2):
        return None
    # Format overlap supports a candidate, not an invented arithmetic mapping.
    # A fully observed unique parent must cover all sampled child records.
    supported = ((coverage['left_unique'] and coverage['left_complete'] and coverage['right'] == 1)
                 or (coverage['right_unique'] and coverage['right_complete'] and coverage['left'] == 1))
    lsql = normalized_key_expression(left_table, left_column, left)
    rsql = normalized_key_expression(right_table, right_column, right)
    if not supported or not lsql or not rsql:
        return None
    overlap = left['normalized'].keys() & right['normalized'].keys()
    return {
        'support': 'supported',
        'support_type': 'format_normalized_key_overlap',
        "overlap_count": len(overlap),
        'overlap_ratio': min(coverage['left'], coverage['right']),
        'coverage': coverage,
        'join_rows': sum(left['normalized'][key] * right['normalized'][key] for key in overlap),
        'normalization_expression': f'{lsql} = {rsql}',
        'overlap_samples': sorted(overlap)[:5],
    }


def _tokens(text: Any) -> set[str]:
    return {
        token
        for token in re.findall(r"[a-z0-9]+", str(text or "").lower())
        if len(token) > 1
    }


def _concept_tokens(text: Any) -> set[str]:
    stopwords = {
        "all",
        "and",
        "are",
        "for",
        "from",
        "have",
        "list",
        "more",
        "name",
        "of",
        "show",
        "than",
        "that",
        "the",
        "their",
        "what",
        "which",
        "with",
    }
    result: set[str] = set()
    for token in _tokens(text):
        if token in stopwords or token.isdigit():
            continue
        result.add(token)
        if token.endswith("ies") and len(token) > 4:
            result.add(token[:-3] + "y")
        elif token.endswith("s") and len(token) > 3:
            result.add(token[:-1])
    return result


def _table_columns(table_profiles: Sequence[Dict[str, Any]]) -> Dict[str, set[str]]:
    result: Dict[str, set[str]] = {}
    for table in table_profiles:
        name = str(table.get("name") or "")
        if not name:
            continue
        result[name.lower()] = {
            str(column.get("name") or "").lower()
            for column in (table.get("columns") or [])
            if isinstance(column, dict) and column.get("name")
        }
    return result


def _parse_sql(sql: str) -> tuple[Optional[exp.Expression], str]:
    try:
        return sqlglot.parse_one(str(sql or ""), read="duckdb"), ""
    except Exception as exc:
        return None, str(exc)


def canonical_sql(sql: str) -> str:
    tree, error = _parse_sql(sql)
    if tree is None:
        return re.sub(r"\s+", " ", str(sql or "").strip()).lower()
    tree = tree.transform(
        lambda node: (
            exp.Identifier(
                this=str(node.this).lower(),
                quoted=False,
            )
            if isinstance(node, exp.Identifier)
            and re.fullmatch(
                r"[A-Za-z_][A-Za-z0-9_$]*",
                str(node.this or ""),
            )
            else node
        )
    )
    try:
        return tree.sql(dialect="duckdb", pretty=False, normalize=True)
    except Exception:
        return tree.sql(dialect="duckdb", pretty=False)


def sql_fingerprint(sql: str) -> str:
    return hashlib.sha256(canonical_sql(sql).encode("utf-8")).hexdigest()[:20]


def normalize_qualified_identifiers(
    sql: str,
    table_profiles: Sequence[Dict[str, Any]],
) -> tuple[str, List[Dict[str, str]]]:
    """Repair only quoted identifiers that exactly match a known table.column."""

    known = _table_columns(table_profiles)
    changes: List[Dict[str, str]] = []

    def replace(match: re.Match[str]) -> str:
        raw = match.group(1)
        if "." not in raw:
            return match.group(0)
        table, column = raw.split(".", 1)
        if column.lower() not in known.get(table.lower(), set()):
            return match.group(0)
        replacement = f'"{table}"."{column}"'
        changes.append({"from": match.group(0), "to": replacement})
        return replacement

    normalized = re.sub(r'"([^"]+\.[^"]+)"', replace, str(sql or ""))
    return normalized, changes


def ast_diagnostics(
    sql: str,
    table_profiles: Sequence[Dict[str, Any]],
    required_columns: Sequence[str],
) -> Dict[str, Any]:
    tree, parse_error = _parse_sql(sql)
    if tree is None:
        return {
            "parseable": False,
            "safe_read_only": False,
            "parse_error": parse_error,
            "blocking_issues": ["sql_parse_error"],
            "referenced_tables": [],
            "referenced_columns": [],
        }

    unsafe_types = (
        exp.Insert,
        exp.Update,
        exp.Delete,
        exp.Create,
        exp.Drop,
        exp.Alter,
        exp.Command,
    )
    unsafe = any(tree.find(kind) is not None for kind in unsafe_types)
    known = _table_columns(table_profiles)
    bindings = inspect_sql_bindings(tree, known)
    referenced_tables = [table.name for table in tree.find_all(exp.Table) if table.name]
    referenced_columns = [column.sql(dialect='duckdb') for column in tree.find_all(exp.Column)
                          if not column.is_star]
    unknown_tables = bindings['unknown_tables']
    unknown_columns = bindings['unknown_columns']
    ambiguous_columns = bindings['ambiguous_unqualified_columns']
    unbound_qualifiers = bindings['unbound_table_qualifiers']

    projected = {
        str(item.alias_or_name or "").strip().lower()
        for item in getattr(tree, "selects", [])
        if str(item.alias_or_name or "").strip()
    }
    required = {
        str(column).strip().lower()
        for column in required_columns
        if str(column).strip()
    }
    missing_required = sorted(required - projected)
    unexpected_outputs = sorted(projected - required) if required else []
    blocking: List[str] = []
    if unsafe:
        blocking.append("not_read_only")
    if unknown_tables:
        blocking.append("unknown_tables")
    if unbound_qualifiers:
        blocking.append("unbound_table_qualifiers")
    if unknown_columns:
        blocking.append("unknown_columns")
    if ambiguous_columns:
        blocking.append("ambiguous_unqualified_columns")
    unknown_column_candidates: Dict[str, List[str]] = {}
    for reference in unknown_columns:
        clean_reference = reference.split(" (", 1)[0]
        column_name = clean_reference.rsplit(".", 1)[-1].lower()
        providers = sorted(
            table_name
            for table_name, columns in known.items()
            if column_name in columns
        )
        if providers:
            unknown_column_candidates[clean_reference] = providers

    return {
        "parseable": True,
        "safe_read_only": not unsafe,
        "canonical_sql": canonical_sql(sql),
        "referenced_tables": list(dict.fromkeys(referenced_tables)),
        "referenced_columns": list(dict.fromkeys(referenced_columns))[:40],
        "unknown_tables": unknown_tables,
        "unbound_table_qualifiers": sorted(set(unbound_qualifiers)),
        "unknown_columns": sorted(set(unknown_columns)),
        "unknown_column_candidates": unknown_column_candidates,
        "ambiguous_unqualified_columns": sorted(set(ambiguous_columns)),
        "binding_analysis_warnings": bindings['binding_analysis_warnings'],
        "projected_output_names": sorted(projected),
        "missing_required_output_names": missing_required,
        "unexpected_output_names": unexpected_outputs,
        "blocking_issues": blocking,
    }


def classify_failure(
    fast_result: Dict[str, Any],
    escalation_reasons: Sequence[str],
    table_profiles: Sequence[Dict[str, Any]],
) -> str:
    reasons = " ".join(map(str, escalation_reasons)).lower()
    error = str(fast_result.get("error") or "").lower()
    sql = str(fast_result.get("last_sql") or "")
    if "high_semantic_risk" in reasons:
        return "high_semantic_risk"
    if "semantic_contract" in error or "explicit ordering" in error or "explicit top/first/last" in error:
        return "aggregation_or_order"
    if "empty_result" in reasons:
        return "empty_result"
    if "missing_required" in reasons or "missing required" in error:
        return "missing_output_contract"
    if any(
        marker in error
        for marker in (
            "conversion error",
            "could not convert",
            "type mismatch",
            "cannot cast",
            "failed to cast",
        )
    ):
        return "type_mismatch"
    diagnostics = ast_diagnostics(sql, table_profiles, [])
    if diagnostics.get("unknown_column_candidates"):
        return "column_provider_mismatch"
    if (
        "referenced table" in error
        or "join" in error
        and "not found" in error
    ):
        return "weak_join_path"
    dirty_columns = [
        str(column.get("name") or "")
        for table in table_profiles
        for column in (table.get("columns") or [])
        if isinstance(column, dict)
        and re.fullmatch(
            r"(?:k\d+|c\d+|col(?:umn)?[_-]?\d+|field[_-]?\d+)",
            str(column.get("name") or ""),
            re.I,
        )
    ]
    if dirty_columns and any(
        marker in error
        for marker in ("column", "binder", "candidate bindings")
    ):
        return "ambiguous_column_binding"
    if any(
        marker in error
        for marker in (
            "syntax",
            "parser",
            "binder",
            "column",
            "table",
            "not found",
        )
    ):
        return "syntax_or_binding"
    if " join " in f" {sql.lower()} ":
        return "weak_join_path"
    return "ambiguous_column_binding"


def _column_row(column: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "name": str(column.get("name") or ""),
        "dtype": str(column.get("dtype") or ""),
        "sample_values": list(column.get("sample_values") or [])[:3],
    }


def _compact_schema(
    table_profiles: Sequence[Dict[str, Any]],
    *,
    question: str,
    required_columns: Sequence[str],
    diagnostics: Dict[str, Any],
    generation_plan: Dict[str, Any],
    max_tables: int = 6,
    max_columns: int = 12,
) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    referenced = {
        str(name).lower()
        for name in diagnostics.get("referenced_tables") or []
    }
    planned = {
        str(name).lower()
        for name in generation_plan.get("selected_tables") or []
    }
    target_tokens = _tokens(
        " ".join(
            [
                question,
                *map(str, required_columns),
                *map(str, generation_plan.get("column_bindings", {}).keys()),
            ]
        )
    )
    scored: List[tuple[float, Dict[str, Any]]] = []
    for table in table_profiles:
        name = str(table.get("name") or "")
        score = 0.0
        if name.lower() in referenced:
            score += 20
        if name.lower() in planned:
            score += 12
        score += len(_tokens(name) & target_tokens) * 3
        for column in table.get("columns") or []:
            score += len(_tokens(column.get("name")) & target_tokens)
        scored.append((score, table))
    scored.sort(key=lambda item: item[0], reverse=True)
    selected = [table for _, table in scored[:max_tables]]
    compact: List[Dict[str, Any]] = []
    for table in selected:
        columns = list(table.get("columns") or [])
        columns.sort(
            key=lambda column: (
                len(_tokens(column.get("name")) & target_tokens),
                bool(column.get("sample_values")),
            ),
            reverse=True,
        )
        compact.append(
            {
                "name": str(table.get("name") or ""),
                "type": table.get("type"),
                "rows": table.get("rows"),
                "columns": [
                    _column_row(column)
                    for column in columns[:max_columns]
                    if isinstance(column, dict)
                ],
            }
        )
    referenced_schema = [
        table
        for table in compact
        if str(table.get("name") or "").lower() in referenced
    ]
    return referenced_schema, compact


def _allowed_evidence_tools(failure_class: str) -> List[str]:
    if failure_class in {
        "syntax_or_binding",
        "column_provider_mismatch",
        "missing_output_contract",
    }:
        return [
            "repair_bindings",
            "submit_candidate",
            "submit_repair",
        ]
    if failure_class == "empty_result":
        return [
            "explain_empty_result",
            "submit_candidate",
            "submit_repair",
        ]
    if failure_class == "weak_join_path":
        return [
            "repair_join_path",
            "submit_candidate",
            "submit_repair",
        ]
    if failure_class == "type_mismatch":
        return [
            "repair_type_mismatch",
            "submit_candidate",
            "submit_repair",
        ]
    if failure_class == "aggregation_or_order":
        return [
            "build_semantic_repair_plan",
            "submit_candidate",
            "submit_repair",
        ]
    if failure_class == "high_semantic_risk":
        return [
            "build_semantic_repair_plan",
            "repair_join_path",
            "explain_empty_result",
            "submit_candidate",
            "submit_repair",
        ]
    return [
        "build_semantic_repair_plan",
        "submit_candidate",
        "submit_repair",
    ]


@dataclass
class RepairPacket:
    failure_class: str
    previous_sql: str
    normalized_sql: str
    execution_error: str
    required_columns: List[str]
    generation_plan: Dict[str, Any]
    ast_diagnostics: Dict[str, Any]
    referenced_schema: List[Dict[str, Any]]
    candidate_schema: List[Dict[str, Any]]
    result_metadata: Dict[str, Any]
    attempted_sql_fingerprints: List[str]
    allowed_evidence_tools: List[str]
    semantic_context: str = ""
    output_contract_mode: str = "enforce"
    mechanical_changes: List[Dict[str, str]] = field(default_factory=list)

    def payload(self) -> Dict[str, Any]:
        return asdict(self)


def build_repair_packet(
    core: CoreToolContext,
    fast_result: Dict[str, Any],
    escalation_reasons: Sequence[str],
) -> RepairPacket:
    previous_sql = str(fast_result.get("last_sql") or "")
    normalized_sql, mechanical_changes = normalize_qualified_identifiers(
        previous_sql,
        list(core.schema_context.get("tables") or []),
    )
    diagnostics = ast_diagnostics(
        normalized_sql or previous_sql,
        list(core.schema_context.get("tables") or []),
        core.required_columns,
    )
    failure_class = classify_failure(
        fast_result,
        escalation_reasons,
        list(core.schema_context.get("tables") or []),
    )
    generation_plan = dict(fast_result.get("generation_plan") or {})
    referenced_schema, candidate_schema = _compact_schema(
        list(core.schema_context.get("tables") or []),
        question=core.question,
        required_columns=core.required_columns,
        diagnostics=diagnostics,
        generation_plan=generation_plan,
    )
    query_data = fast_result.get("query_result_data") or {}
    attempted_sql = [
        str(item.get("sql") or "")
        for item in (fast_result.get("sql_history") or [])
        if isinstance(item, dict) and item.get("sql")
    ]
    if previous_sql:
        attempted_sql.append(previous_sql)
    fingerprints = list(
        dict.fromkeys(
            sql_fingerprint(sql)
            for sql in attempted_sql
            if sql.strip()
        )
    )
    return RepairPacket(
        failure_class=failure_class,
        previous_sql=previous_sql,
        normalized_sql=normalized_sql,
        execution_error=str(fast_result.get("error") or ""),
        required_columns=list(core.required_columns),
        generation_plan=generation_plan,
        ast_diagnostics=diagnostics,
        referenced_schema=referenced_schema,
        candidate_schema=candidate_schema,
        result_metadata={
            "escalation_reasons": list(escalation_reasons),
            "columns": list(query_data.get("columns") or []),
            "row_count": int(query_data.get("row_count") or 0),
            "preview": list(query_data.get("data") or [])[:3],
        },
        attempted_sql_fingerprints=fingerprints,
        allowed_evidence_tools=_allowed_evidence_tools(failure_class),
        semantic_context=str(core.semantic_context or ""),
        mechanical_changes=mechanical_changes,
    )


@dataclass
class RepairToolContext:
    question: str
    datasource_specs: Sequence[Dict[str, Any]]
    required_columns: Sequence[str]
    fast_result: Dict[str, Any]
    escalation_reasons: Sequence[str]
    config: ExtractionConfig
    semantic_context: str = ""
    output_contract_mode: str = "enforce"

    core: CoreToolContext = field(init=False)
    packet: RepairPacket = field(init=False)
    evidence_calls: int = field(default=0, init=False)
    submission_count: int = field(default=0, init=False)
    proposal_count: int = field(default=0, init=False)
    static_rejection_count: int = field(default=0, init=False)
    submitted_fingerprints: List[str] = field(default_factory=list, init=False)
    mechanical_repair_applied: bool = field(default=False, init=False)
    selected_source: str = field(default="none", init=False)
    _frames: Optional[Dict[str, pd.DataFrame]] = field(default=None, init=False)
    last_evidence: Dict[str, Any] = field(default_factory=dict, init=False)
    evidence_cache: Dict[str, Dict[str, Any]] = field(
        default_factory=dict,
        init=False,
    )
    evidence_history: List[Dict[str, Any]] = field(
        default_factory=list,
        init=False,
    )
    repair_candidates: Dict[str, Dict[str, Any]] = field(
        default_factory=dict,
        init=False,
    )
    candidate_fingerprints: Dict[str, str] = field(
        default_factory=dict,
        init=False,
    )

    def __post_init__(self) -> None:
        self.core = CoreToolContext(
            question=self.question,
            datasource_specs=self.datasource_specs,
            required_columns=list(self.required_columns),
            semantic_context=str(self.semantic_context or ""),
            preview_rows=self.config.preview_rows,
            sample_values=self.config.sample_values,
            semantic_contract_mode=self.config.semantic_contract_mode,
            semantic_observation_mode="review" if self.config.repair_policy_mode == "adaptive_evidence" else "off",
        )
        self.core.resolved_tool_policy = "repair_specialist"
        self.packet = build_repair_packet(
            self.core,
            self.fast_result,
            self.escalation_reasons,
        )
        if self.config.repair_policy_mode == "adaptive_evidence":
            self._configure_adaptive_tools(self.fast_result)
        self.packet.output_contract_mode = self.output_contract_mode
        if not self.config.repair_compact_context:
            full_schema = list(
                self.core.schema_context.get("tables") or []
            )
            self.packet.candidate_schema = full_schema
            referenced = {
                str(name).lower()
                for name in self.packet.ast_diagnostics.get(
                    "referenced_tables"
                )
                or []
            }
            self.packet.referenced_schema = [
                table
                for table in full_schema
                if str(table.get("name") or "").lower() in referenced
            ]
        if int(self.config.repair_max_evidence_calls) <= 0:
            self.packet.allowed_evidence_tools = ["submit_repair"]
        self.submitted_fingerprints = list(
            self.packet.attempted_sql_fingerprints
        )

    @property
    def allowed_tools(self) -> List[str]:
        return list(self.packet.allowed_evidence_tools)

    def _configure_adaptive_tools(self, fast_result: Dict[str, Any]) -> None:
        from ..core.repair_policy import adaptive_failure_class
        self.packet.failure_class = adaptive_failure_class(
            fast_result, self.escalation_reasons, self.packet.failure_class)
        primary = _allowed_evidence_tools(self.packet.failure_class)
        if (self.packet.failure_class in {"type_mismatch", "aggregation_or_order", "public_result_violation", "semantic_observation"}
                or not self.packet.ast_diagnostics.get("parseable")):
            primary = ["inspect_repair_evidence", *primary]
        else:
            primary = [*primary, "inspect_repair_evidence"]
        self.packet.allowed_evidence_tools = list(dict.fromkeys(primary))
        self.packet.allowed_evidence_tools.append("accept_observed_result")
        if self.packet.failure_class == "empty_result":
            self.packet.allowed_evidence_tools.append("accept_empty_result")
        if int(self.config.repair_max_evidence_calls) <= 0:
            self.packet.allowed_evidence_tools = ["submit_repair"]

    def inspect_repair_evidence(self, focus: str = "failure") -> Dict[str, Any]:
        if self.config.repair_policy_mode != "adaptive_evidence" or focus not in {"failure", "source_search"}:
            return _err({"success": False, "error_type": "unsupported_repair_diagnostic"})
        args = {"focus": focus}
        if focus == 'source_search':
            from ..core.semantic_observations import sql_hash
            previous = self.last_evidence or {}
            if (previous.get('diagnostic_focus') == 'source_roles_and_actual_join_expressions'
                    and previous.get('diagnostic_sql_sha256') == sql_hash(self.packet.normalized_sql)):
                return _ok({'success': True, 'cached': True, 'new_evidence_calls': 0,
                    'sql_sha256': previous['diagnostic_sql_sha256'],
                    'remaining_evidence_calls': max(0, self.config.repair_max_evidence_calls - self.evidence_calls),
                    'instruction': 'The preceding packet already searched these cached source roles for this original SQL. '
                                   'Repeating it adds no evidence. Use the remaining budget to verify a specific uncertain key, '
                                   'or submit a question-grounded repair; do not infer a foreign key from overlap alone.'})
        budget = self._consume_evidence_budget("inspect_repair_evidence", args)
        if budget:
            return budget
        from ..core.repair_policy import inspect_repair
        payload = inspect_repair(self, focus)
        self.last_evidence = payload
        return self._store_evidence("inspect_repair_evidence", args, _ok(payload))

    def accept_observed_result(self, rationale: str) -> Dict[str, Any]:
        """Review a soft source observation without overriding hard contracts."""
        from ..core.repair_policy import public_result_checks
        from ..core.semantic_observations import saved_activity
        if (self.config.repair_policy_mode != "adaptive_evidence" or self.evidence_calls <= 0
                or len(str(rationale).strip()) < 20):
            return _err({"success": False, "error_type": "review_requires_evidence_and_rationale"})
        if self.submission_count >= max(1, self.config.repair_max_submissions):
            return _err({"success": False, "error_type": "repair_budget_exhausted"})
        sql = self.core.last_sql or self.packet.normalized_sql
        self.submission_count += 1
        response = _tool_payload(self.core.execute_sql(sql))
        current = {"last_sql": sql, "query_result_data": self.core.last_success, "sql_history": self.core.sql_history}
        reasons, checks = public_result_checks(current, self.semantic_context, contract_mode=self.output_contract_mode)
        observed = saved_activity(current)
        if (not response.get("success") or not self.core.last_success or self.core.last_success.get("row_count", 0) <= 0
                or reasons or not observed.get("review_required")):
            self.core.last_success = None
            self.core.last_error = json.dumps(checks, default=str) if reasons else "No successful nonempty soft-observation result to accept."
            return _err({"success": False, "error_type": "review_acceptance_refused", "checks": checks})
        self.semantic_review_acceptance = {"sql_sha256": observed["sql_sha256"],
            "evidence_sha256": observed["evidence_sha256"], "rationale": str(rationale).strip(),
            "status": "agent_reviewed_not_semantically_proven"}
        self.selected_source = "reviewed_observed_result"
        return _ok({"success": True, "review": self.semantic_review_acceptance})

    def accept_empty_result(self, rationale: str) -> Dict[str, Any]:
        """Explicit model review plus a fresh execution, never broaden predicates."""
        observed_empty = any(item["tool"] == "explain_empty_result"
            and item.get("payload", {}).get("success")
            and any(stage.get("stage") == "original" and stage.get("row_count") == 0
                    for stage in item.get("payload", {}).get("stages", [])) for item in self.evidence_history)
        if (self.config.repair_policy_mode != "adaptive_evidence" or self.packet.failure_class != "empty_result"
                or not observed_empty or len(str(rationale).strip()) < 20):
            return _err({"success": False, "error_type": "empty_review_requires_evidence_and_rationale"})
        if self.submission_count >= max(1, int(self.config.repair_max_submissions)):
            return _err({"success": False, "error_type": "repair_budget_exhausted"})
        diagnostics = ast_diagnostics(self.packet.normalized_sql,
            self.core.schema_context.get("tables", []), self.required_columns)
        if diagnostics.get("blocking_issues") or diagnostics.get("missing_required_output_names"):
            return _err({"success": False, "error_type": "repair_static_validation_failed", "diagnostics": diagnostics})
        self.submission_count += 1
        previous_policy = self.core.resolved_tool_policy
        try:
            self.core.resolved_tool_policy = "direct_fast"
            payload = _tool_payload(self.core.execute_sql(self.packet.normalized_sql))
        finally:
            self.core.resolved_tool_policy = previous_policy
        success = self.core.last_success
        if not payload.get("success") or not success or success.get("row_count") != 0:
            self.core.last_success = None
            return _err({"success": False, "error_type": "empty_result_not_reconfirmed"})
        from ..core.repair_policy import public_result_checks
        reasons, checks = public_result_checks({"query_result_data": success}, self.semantic_context,
            contract_mode=self.output_contract_mode)
        if reasons:
            self.core.last_success = None
            self.core.last_error = json.dumps(checks, default=str)
            return _err({"success": False, "error_type": "public_result_validation_failed", "checks": checks})
        self.selected_source = "reviewed_empty_result"
        self.empty_result_rationale = str(rationale).strip()
        from ..core.semantic_observations import saved_activity
        observed = saved_activity({"last_sql": self.packet.normalized_sql, "sql_history": self.core.sql_history})
        if observed.get("review_required"):
            self.semantic_review_acceptance = {"sql_sha256": observed["sql_sha256"],
                "evidence_sha256": observed["evidence_sha256"], "rationale": self.empty_result_rationale,
                "status": "agent_reviewed_not_semantically_proven"}
        return _ok({"success": True, "row_count": 0, "empty_result_reviewed": True,
                    "scope": "Observed empty population, not proof of semantic correctness."})

    def _load_frames(self) -> Dict[str, pd.DataFrame]:
        if self._frames is None:
            self._frames = load_native_tables(self.datasource_specs)
        return self._frames

    @staticmethod
    def _cache_key(tool_name: str, args: Dict[str, Any]) -> str:
        serialized = json.dumps(
            args,
            sort_keys=True,
            ensure_ascii=False,
            default=str,
            separators=(",", ":"),
        )
        return f"{tool_name}:{hashlib.sha256(serialized.encode('utf-8')).hexdigest()}"

    def _cached_evidence(
        self,
        tool_name: str,
        args: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        cached = self.evidence_cache.get(self._cache_key(tool_name, args))
        if not cached:
            return None
        payload = dict(_tool_payload(cached))
        payload["cached"] = True
        return _ok(payload) if not cached.get("isError") else _err(payload)

    def _consume_evidence_budget(
        self,
        tool_name: str,
        args: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        cached = self._cached_evidence(tool_name, args)
        if cached:
            return cached
        if self.evidence_calls >= max(
            0,
            int(self.config.repair_max_evidence_calls),
        ):
            return _err(
                {
                    "success": False,
                    "error_type": "repair_evidence_budget_exhausted",
                }
            )
        self.evidence_calls += 1
        return None

    def _store_evidence(
        self,
        tool_name: str,
        args: Dict[str, Any],
        response: Dict[str, Any],
    ) -> Dict[str, Any]:
        key = self._cache_key(tool_name, args)
        self.evidence_cache[key] = response
        payload = _tool_payload(response)
        serialized = json.dumps(
            payload,
            ensure_ascii=False,
            default=str,
            separators=(",", ":"),
        )
        self.evidence_history.append(
            {
                "tool": tool_name,
                "cache_key": key.split(":", 1)[1],
                "is_error": bool(response.get("isError")),
                "payload_chars": len(serialized),
                "payload_sha256": hashlib.sha256(
                    serialized.encode("utf-8")
                ).hexdigest(),
                "payload": payload,
            }
        )
        return response

    @staticmethod
    def _table_aliases(tree: exp.Expression) -> Dict[str, str]:
        aliases: Dict[str, str] = {}
        for table in tree.find_all(exp.Table):
            name = str(table.name or "")
            alias = str(table.alias_or_name or name)
            if name:
                aliases[name.lower()] = alias
        return aliases

    def _actual_table_name(self, table_name: str) -> str:
        requested = str(table_name or "").lower()
        for table in self.core.schema_context.get("tables") or []:
            name = str(table.get("name") or "")
            if name.lower() == requested:
                return name
        return str(table_name or "")

    def _normalize_output_contract_sql(self, sql: str) -> str:
        required = list(self.core.required_columns)
        if len(required) != 1:
            return sql
        tree, _ = _parse_sql(sql)
        if tree is None:
            return sql
        selects = list(getattr(tree, "selects", []) or [])
        projected = {
            str(expression.alias_or_name or "").lower()
            for expression in selects
        }
        if required[0].lower() in projected:
            return sql
        question = _norm(self.question)
        ranked: List[tuple[float, exp.Expression]] = []
        for expression in selects:
            source = (
                expression.this
                if isinstance(expression, exp.Alias)
                else expression
            )
            columns = list(source.find_all(exp.Column))
            if len(columns) != 1:
                continue
            column = columns[0]
            table_token = _norm(column.table)
            alias_token = _norm(expression.alias_or_name)
            required_token = _norm(required[0])
            position = (
                question.find(table_token)
                if table_token and table_token in question
                else len(question) + 20
            )
            score = (
                (10 if required_token in alias_token else 0)
                + (6 if required_token == _norm(column.name) else 0)
                + max(0, 8 - position / max(1, len(question)) * 8)
            )
            ranked.append((score, source))
        if not ranked:
            return sql
        ranked.sort(key=lambda item: item[0], reverse=True)
        tree.set(
            "expressions",
            [exp.alias_(ranked[0][1].copy(), required[0])],
        )
        return tree.sql(dialect="duckdb")

    @staticmethod
    def _join_expression(
        evidence: Dict[str, Any],
        aliases: Dict[str, str],
    ) -> Optional[exp.Expression]:
        expression = str(
            evidence.get("normalization_expression")
            or (
                f"{evidence.get('left')} = {evidence.get('right')}"
                if evidence.get("left") and evidence.get("right")
                else ""
            )
        )
        if not expression:
            return None
        try:
            condition = sqlglot.parse_one(expression, dialect="duckdb")
        except Exception:
            return None
        for column in condition.find_all(exp.Column):
            table = str(column.table or "")
            alias = aliases.get(table.lower())
            if alias:
                column.set("table", exp.to_identifier(alias))
        return condition

    def _register_candidate(
        self,
        sql: str,
        *,
        source_tool: str,
        operation: str,
        confidence: str,
        evidence: Optional[Dict[str, Any]] = None,
        rank_score: float = 0.0,
    ) -> Optional[Dict[str, Any]]:
        normalized, normalizations = normalize_qualified_identifiers(
            sql,
            list(self.core.schema_context.get("tables") or []),
        )
        normalized = self._normalize_output_contract_sql(normalized)
        fingerprint = sql_fingerprint(normalized)
        if not normalized or fingerprint in self.packet.attempted_sql_fingerprints:
            return None
        if fingerprint in self.candidate_fingerprints:
            candidate_id = self.candidate_fingerprints[fingerprint]
            existing = self.repair_candidates[candidate_id]
            if float(rank_score) > float(
                existing.get("rank_score") or 0.0
            ):
                existing.update(
                    {
                        "source_tool": source_tool,
                        "operation": operation,
                        "confidence": confidence,
                        "rank_score": round(float(rank_score), 4),
                        "evidence": dict(evidence or {}),
                    }
                )
            return existing
        diagnostics = ast_diagnostics(
            normalized,
            list(self.core.schema_context.get("tables") or []),
            self.core.required_columns,
        )
        if (
            not diagnostics.get("parseable")
            or not diagnostics.get("safe_read_only")
            or diagnostics.get("blocking_issues")
            or diagnostics.get("unexpected_output_names")
        ):
            return None
        parsed_tree, _ = _parse_sql(normalized)
        if parsed_tree is not None:
            for equality in parsed_tree.find_all(exp.EQ):
                if (
                    isinstance(equality.left, exp.Column)
                    and isinstance(equality.right, exp.Column)
                    and equality.left.sql(dialect="duckdb").lower()
                    == equality.right.sql(dialect="duckdb").lower()
                ):
                    return None
        candidate_id = f"candidate_{len(self.repair_candidates) + 1}"
        row_count = self._query_count(normalized)
        if row_count is None or row_count <= 0:
            return None
        candidate = {
            "candidate_id": candidate_id,
            "sql": normalized,
            "source_tool": source_tool,
            "operation": operation,
            "confidence": confidence,
            "rank_score": round(float(rank_score), 4),
            "preflight_row_count": row_count,
            "normalizations": normalizations,
            "evidence": dict(evidence or {}),
        }
        self.repair_candidates[candidate_id] = candidate
        self.candidate_fingerprints[fingerprint] = candidate_id
        return candidate

    def _candidate_summary(self) -> Dict[str, Any]:
        candidates = sorted(
            self.repair_candidates.values(),
            key=lambda row: (
                int(row.get("preflight_row_count") or 0) > 0,
                float(row.get("rank_score") or 0.0),
                row.get("confidence") == "high",
            ),
            reverse=True,
        )
        recommended = next(
            (
                row
                for row in candidates
                if int(row.get("preflight_row_count") or 0) > 0
                and row.get('operation') != 'replace_unsupported_join'
            ),
            None,
        )
        return {
            "candidate_repairs": candidates[:8],
            "recommended_candidate_id": (
                recommended.get("candidate_id") if recommended else ""
            ),
            "instruction": (
                "Call submit_candidate with recommended_candidate_id. "
                "Do not rewrite or copy the candidate SQL."
                if recommended
                else (
                    "No candidate is safe for automatic submission. Nonempty results "
                    "and overlapping IDs do not establish a relationship. Check the "
                    "source and key roles, then make one evidence-backed submit_repair call."
                )
            ),
        }

    def _add_join_candidates(
        self,
        tree: exp.Expression,
        table_name: str,
    ) -> List[tuple[exp.Expression, Dict[str, Any]]]:
        actual_name = self._actual_table_name(table_name)
        aliases = self._table_aliases(tree)
        if actual_name.lower() in aliases:
            return [(tree.copy(), {})]
        existing = set(aliases)
        alternatives = self._join_alternatives(
            exclude=set(),
            connect_table=actual_name.lower(),
            connect_to=existing,
        )
        rows: List[tuple[exp.Expression, Dict[str, Any]]] = []
        for join_evidence in alternatives[:4]:
            candidate = tree.copy()
            candidate_aliases = self._table_aliases(candidate)
            candidate_aliases[actual_name.lower()] = actual_name
            condition = self._join_expression(
                join_evidence,
                candidate_aliases,
            )
            if condition is None:
                continue
            joins = list(candidate.args.get("joins") or [])
            joins.append(
                exp.Join(
                    this=exp.to_table(actual_name),
                    on=condition,
                    kind="INNER",
                )
            )
            candidate.set("joins", joins)
            rows.append((candidate, join_evidence))
        return rows

    @staticmethod
    def _replace_column_reference(
        tree: exp.Expression,
        old_reference: str,
        new_reference: str,
    ) -> int:
        old_clean = old_reference.split(" (", 1)[0]
        old_parts = old_clean.rsplit(".", 1)
        old_table = old_parts[0].lower() if len(old_parts) == 2 else ""
        old_column = old_parts[-1].lower()
        new_table, new_column = new_reference.rsplit(".", 1)
        replacements = 0
        for column in tree.find_all(exp.Column):
            column_name = str(column.name or "").lower()
            column_table = str(column.table or "").lower()
            quoted_qualified = (
                not column_table
                and column_name == old_clean.lower()
            )
            if column_name != old_column and not quoted_qualified:
                continue
            if (
                old_table
                and not quoted_qualified
                and column_table != old_table
            ):
                continue
            column.set("this", exp.to_identifier(new_column))
            column.set("table", exp.to_identifier(new_table))
            replacements += 1
        return replacements

    @staticmethod
    def _column_matches_reference(
        column: exp.Column,
        reference: str,
    ) -> bool:
        clean = reference.split(" (", 1)[0]
        parts = clean.rsplit(".", 1)
        expected_table = parts[0].lower() if len(parts) == 2 else ""
        expected_column = parts[-1].lower()
        column_name = str(column.name or "").lower()
        column_table = str(column.table or "").lower()
        return (
            column_name == expected_column
            and (not expected_table or column_table == expected_table)
        ) or (
            not column_table and column_name == clean.lower()
        )

    def _column_substitutions(
        self,
        tree: exp.Expression,
        reference: str,
    ) -> List[Dict[str, Any]]:
        clean = reference.split(" (", 1)[0]
        parts = clean.rsplit(".", 1)
        qualifier = parts[0] if len(parts) == 2 else ""
        old_column = parts[-1]
        alias_to_physical: Dict[str, str] = {}
        physical_to_alias: Dict[str, str] = {}
        for table in tree.find_all(exp.Table):
            physical = str(table.name or "")
            alias = str(table.alias_or_name or physical)
            alias_to_physical[alias.lower()] = physical
            alias_to_physical[physical.lower()] = physical
            physical_to_alias[physical.lower()] = alias
        physical = alias_to_physical.get(qualifier.lower(), qualifier)
        table_name, frame = self._resolve_frame(physical)
        if frame is None or not table_name:
            return []

        matched_columns = [
            column
            for column in tree.find_all(exp.Column)
            if self._column_matches_reference(column, reference)
        ]
        literal_values: set[str] = set()
        aggregate_context = False
        for column in matched_columns:
            node: Optional[exp.Expression] = column
            for _ in range(5):
                node = node.parent if node is not None else None
                if node is None:
                    break
                if isinstance(node, exp.AggFunc):
                    aggregate_context = True
                if isinstance(
                    node,
                    (
                        exp.EQ,
                        exp.NEQ,
                        exp.GT,
                        exp.GTE,
                        exp.LT,
                        exp.LTE,
                    ),
                ):
                    for literal in node.find_all(exp.Literal):
                        literal_values.add(_join_norm(literal.this))
                    break

        rows: List[Dict[str, Any]] = []
        for candidate_column in frame.columns:
            name = str(candidate_column)
            if name.lower() == old_column.lower():
                continue
            series = frame[candidate_column]
            numeric = pd.api.types.is_numeric_dtype(series)
            values = {
                _join_norm(value)
                for value in series.dropna().head(2000).tolist()
                if _join_norm(value)
            }
            literal_hits = sorted(literal_values & values)
            name_overlap = len(
                _tokens(old_column) & _tokens(candidate_column)
            )
            score = (
                len(literal_hits) * 30
                + name_overlap * 8
                + (6 if aggregate_context and numeric else 0)
                + (3 if literal_values and numeric else 0)
                + (
                    2
                    if _is_key_like(old_column)
                    == _is_key_like(candidate_column)
                    else -3
                )
            )
            if not literal_hits and not numeric and not name_overlap:
                continue
            rows.append(
                {
                    "reference": (
                        f"{physical_to_alias.get(table_name.lower(), qualifier)}."
                        f"{name}"
                    ),
                    "table": table_name,
                    "column": name,
                    "dtype": str(series.dtype),
                    "sample_values": [
                        str(value)
                        for value in series.dropna().head(5).tolist()
                    ],
                    "distinct_count": int(series.nunique(dropna=True)),
                    "literal_hits": literal_hits,
                    "aggregate_numeric": bool(
                        aggregate_context and numeric
                    ),
                    "score": score,
                }
            )
        rows.sort(key=lambda row: row["score"], reverse=True)
        return rows[:6]

    def _build_dirty_column_candidates(
        self,
        tree: exp.Expression,
        diagnostics: Dict[str, Any],
    ) -> List[Dict[str, Any]]:
        unknown_references = list(diagnostics.get("unknown_columns") or [])
        if not unknown_references:
            return []
        beams: List[tuple[exp.Expression, List[Dict[str, Any]], float]] = [
            (tree.copy(), [], 0.0)
        ]
        for reference in unknown_references[:3]:
            substitutions = self._column_substitutions(tree, reference)
            if not substitutions:
                continue
            next_beams: List[
                tuple[exp.Expression, List[Dict[str, Any]], float]
            ] = []
            for beam_tree, changes, score in beams:
                for substitution in substitutions[:4]:
                    candidate_tree = beam_tree.copy()
                    changed = self._replace_column_reference(
                        candidate_tree,
                        reference,
                        substitution["reference"],
                    )
                    if changed:
                        next_beams.append(
                            (
                                candidate_tree,
                                [*changes, substitution],
                                score + float(substitution["score"]),
                            )
                        )
            if next_beams:
                beams = sorted(
                    next_beams,
                    key=lambda item: item[2],
                    reverse=True,
                )[:12]
        generated: List[Dict[str, Any]] = []
        for candidate_tree, changes, score in beams:
            if not changes:
                continue
            candidate = self._register_candidate(
                candidate_tree.sql(dialect="duckdb"),
                source_tool="repair_bindings",
                operation="infer_dirty_column_binding",
                confidence=(
                    "high"
                    if any(change["literal_hits"] for change in changes)
                    else "medium"
                ),
                evidence={"column_substitutions": changes},
                rank_score=score,
            )
            if candidate:
                generated.append(candidate)
        return generated

    def _build_projection_candidates(
        self,
        tree: exp.Expression,
        diagnostics: Dict[str, Any],
    ) -> List[Dict[str, Any]]:
        required = list(self.core.required_columns)
        selects = list(getattr(tree, "selects", []) or [])
        if (
            len(required) != 1
            or len(selects) <= 1
            or not diagnostics.get("missing_required_output_names")
        ):
            return []
        question = _norm(self.question)
        generated: List[Dict[str, Any]] = []
        for expression in selects:
            source = expression.this if isinstance(expression, exp.Alias) else expression
            columns = list(source.find_all(exp.Column))
            if len(columns) != 1:
                continue
            column = columns[0]
            table_token = _norm(column.table)
            alias_token = _norm(expression.alias_or_name)
            required_token = _norm(required[0])
            position = (
                question.find(table_token)
                if table_token and table_token in question
                else len(question) + 20
            )
            score = (
                (10 if required_token in alias_token else 0)
                + (6 if required_token == _norm(column.name) else 0)
                + max(0, 8 - position / max(1, len(question)) * 8)
            )
            candidate_tree = tree.copy()
            candidate_tree.set(
                "expressions",
                [exp.alias_(source.copy(), required[0])],
            )
            candidate = self._register_candidate(
                candidate_tree.sql(dialect="duckdb"),
                source_tool="repair_bindings",
                operation="select_required_output",
                confidence="high",
                evidence={
                    "source_expression": source.sql(dialect="duckdb"),
                    "original_alias": expression.alias_or_name,
                },
                rank_score=score,
            )
            if candidate:
                generated.append(candidate)
        return generated

    def repair_bindings(self) -> Dict[str, Any]:
        args = {"sql": self.packet.normalized_sql}
        cached = self._cached_evidence("repair_bindings", args)
        if cached:
            return cached
        semantic_response = self.find_semantic_evidence(
            sorted(
                {
                    *self.core.required_columns,
                    *_concept_tokens(self.question),
                }
            )[:16],
            [],
        )
        semantic_payload = _tool_payload(semantic_response)
        if semantic_response.get("isError"):
            return semantic_response
        tree, parse_error = _parse_sql(self.packet.normalized_sql)
        if tree is None:
            response = _err(
                {
                    "success": False,
                    "error_type": "sql_parse_error",
                    "error": parse_error,
                }
            )
            return self._store_evidence("repair_bindings", args, response)

        diagnostics = ast_diagnostics(
            self.packet.normalized_sql,
            list(self.core.schema_context.get("tables") or []),
            self.core.required_columns,
        )
        required = list(self.core.required_columns)
        selects = list(getattr(tree, "selects", []) or [])
        working_tree = tree
        if (
            required
            and len(selects) == len(required)
            and (
                diagnostics.get("missing_required_output_names")
                or diagnostics.get("unexpected_output_names")
            )
        ):
            working_tree = tree.copy()
            working_tree.set(
                "expressions",
                [
                    exp.alias_(
                        (
                            expression.this.copy()
                            if isinstance(expression, exp.Alias)
                            else expression.copy()
                        ),
                        output_name,
                    )
                    for expression, output_name in zip(
                        selects,
                        required,
                    )
                ],
            )
        provider_repairs: List[Dict[str, Any]] = []
        for reference, providers in (
            diagnostics.get("unknown_column_candidates") or {}
        ).items():
            column_name = reference.split(" (", 1)[0].rsplit(".", 1)[-1]
            for provider in providers[:4]:
                actual_provider = self._actual_table_name(provider)
                joined_trees = self._add_join_candidates(
                    working_tree,
                    actual_provider,
                )
                for candidate_tree, join_evidence in joined_trees:
                    aliases = self._table_aliases(candidate_tree)
                    provider_alias = aliases.get(
                        actual_provider.lower(),
                        actual_provider,
                    )
                    changed = self._replace_column_reference(
                        candidate_tree,
                        reference,
                        f"{provider_alias}.{column_name}",
                    )
                    if not changed:
                        continue
                    candidate = self._register_candidate(
                        candidate_tree.sql(dialect="duckdb"),
                        source_tool="repair_bindings",
                        operation="rebind_column_provider",
                        confidence="high" if len(providers) == 1 else "medium",
                        evidence={
                            "old_reference": reference,
                            "new_provider": actual_provider,
                            "join": join_evidence,
                        },
                        rank_score=(
                            100.0
                            if len(providers) == 1
                            else 60.0
                            + float(
                                join_evidence.get(
                                    "overlap_ratio",
                                    0.0,
                                )
                            )
                            * 10.0
                        ),
                    )
                    if candidate:
                        provider_repairs.append(candidate)

        dirty_repairs = self._build_dirty_column_candidates(
            working_tree,
            diagnostics,
        )
        projection_repairs = self._build_projection_candidates(
            tree,
            diagnostics,
        )

        if (
            required
            and len(selects) == len(required)
            and (
                diagnostics.get("missing_required_output_names")
                or diagnostics.get("unexpected_output_names")
            )
        ):
            alias_tree = tree.copy()
            alias_tree.set(
                "expressions",
                [
                    exp.alias_(
                        (
                            expression.this.copy()
                            if isinstance(expression, exp.Alias)
                            else expression.copy()
                        ),
                        output_name,
                    )
                    for expression, output_name in zip(
                        selects,
                        required,
                    )
                ],
            )
            self._register_candidate(
                alias_tree.sql(dialect="duckdb"),
                source_tool="repair_bindings",
                operation="normalize_output_contract",
                confidence="high",
                evidence={"required_columns": required},
            )

        result = {
            "success": True,
            "diagnostics": diagnostics,
            "provider_repairs_found": len(provider_repairs),
            "dirty_column_repairs_found": len(dirty_repairs),
            "projection_repairs_found": len(projection_repairs),
            "semantic_evidence": semantic_payload,
            **self._candidate_summary(),
        }
        self.last_evidence = result
        return self._store_evidence(
            "repair_bindings",
            args,
            _ok(result),
        )

    def try_mechanical_repair(self) -> Optional[Dict[str, Any]]:
        if (
            not self.packet.mechanical_changes
            or not self.packet.normalized_sql
            or canonical_sql(self.packet.normalized_sql)
            == canonical_sql(self.packet.previous_sql)
        ):
            return None
        self.mechanical_repair_applied = True
        response = self.core.execute_sql(self.packet.normalized_sql)
        payload = _tool_payload(response)
        if self.core.last_success and payload.get("success") and self.config.repair_policy_mode == "adaptive_evidence":
            from ..core.repair_policy import public_result_checks
            reasons, checks = public_result_checks({"query_result_data": self.core.last_success},
                self.semantic_context, contract_mode=self.output_contract_mode)
            from ..core.semantic_observations import activity_review_reasons
            reasons.extend(activity_review_reasons({"last_sql": self.packet.normalized_sql,
                "sql_history": self.core.sql_history}))
            if reasons:
                self.fast_result = {**self.fast_result, "query_result_data": self.core.last_success}
                self.escalation_reasons = list(dict.fromkeys([*self.escalation_reasons, *reasons]))
                payload.update(success=False, error=json.dumps(checks, default=str))
        if (
            self.core.last_success
            and int(self.core.last_success.get("row_count") or 0) > 0
            and payload.get("success")
        ):
            self.selected_source = "deterministic_repair"
            return self.result_payload()
        self.core.last_success = None
        new_error = str(
            payload.get("error") or self.core.last_error or ""
        )
        self.packet.execution_error = new_error
        self.packet.ast_diagnostics = ast_diagnostics(
            self.packet.normalized_sql,
            list(self.core.schema_context.get("tables") or []),
            self.core.required_columns,
        )
        updated_fast = {
            **self.fast_result,
            "last_sql": self.packet.normalized_sql,
            "error": new_error,
        }
        self.packet.failure_class = classify_failure(
            updated_fast,
            self.escalation_reasons,
            list(self.core.schema_context.get("tables") or []),
        )
        self.packet.allowed_evidence_tools = _allowed_evidence_tools(
            self.packet.failure_class
        )
        if self.config.repair_policy_mode == "adaptive_evidence":
            self._configure_adaptive_tools(updated_fast)
        normalized_fingerprint = sql_fingerprint(
            self.packet.normalized_sql
        )
        if normalized_fingerprint not in self.submitted_fingerprints:
            self.submitted_fingerprints.append(normalized_fingerprint)
        if normalized_fingerprint not in (
            self.packet.attempted_sql_fingerprints
        ):
            self.packet.attempted_sql_fingerprints.append(
                normalized_fingerprint
            )
        self.packet.result_metadata["mechanical_attempt"] = {
            "executed": True,
            "success": False,
            "error": new_error,
        }
        return None

    def find_semantic_evidence(
        self,
        search_terms: Sequence[str],
        candidate_tables: Sequence[str],
    ) -> Dict[str, Any]:
        args = {
            "search_terms": list(search_terms),
            "candidate_tables": list(candidate_tables),
        }
        exhausted = self._consume_evidence_budget(
            "find_semantic_evidence",
            args,
        )
        if exhausted:
            return exhausted
        explicit_terms = [
            _norm(term)
            for term in search_terms
            if _norm(term)
        ]
        name_terms = list(
            dict.fromkeys(
                [
                    *explicit_terms,
                    *[
                        _norm(column)
                        for column in self.required_columns
                        if _norm(column)
                    ],
                    *sorted(_concept_tokens(self.question)),
                ]
            )
        )[:16]
        value_terms = explicit_terms[:8]
        candidate_names = {
            str(name).lower()
            for name in candidate_tables
            if str(name).strip()
        }
        rows: List[Dict[str, Any]] = []
        for table_name, frame in self._load_frames().items():
            for column in frame.columns:
                series = frame[column]
                samples = [
                    str(value)
                    for value in series.dropna().head(500).tolist()
                ]
                column_norm = _norm(column)
                name_hits = [
                    term for term in name_terms if term in column_norm
                ]
                value_hits = [
                    term
                    for term in value_terms
                    if any(term in _norm(value) for value in samples)
                ]
                semantic_score = (
                    len(value_hits) * 5 + len(name_hits) * 2
                )
                if not semantic_score:
                    continue
                score = semantic_score + (
                    1 if table_name.lower() in candidate_names else 0
                )
                rows.append(
                    {
                        "table": table_name,
                        "column": str(column),
                        "dtype": str(series.dtype),
                        "name_hits": name_hits,
                        "value_hits": value_hits,
                        "sample_values": samples[:3],
                        "distinct_count": int(series.nunique(dropna=True)),
                        "table_columns": [
                            str(name) for name in frame.columns[:12]
                        ],
                        "score": score,
                    }
                )
        rows.sort(key=lambda row: row["score"], reverse=True)
        selected_rows = rows[:8]
        if self.config.repair_policy_mode == "adaptive_evidence":
            from ..core.repair_policy import role_evidence
            selected_rows = role_evidence(self)['evidence']
        hit_tables = {
            str(row["table"]).lower() for row in selected_rows
        }
        supported_joins = self._join_alternatives(
            exclude=set(),
            focus_tables=hit_tables,
        )
        required_names = {
            _norm(column)
            for column in self.required_columns
            if _norm(column)
        }
        output_rows = [
            row
            for row in selected_rows
            if (self.config.repair_policy_mode == "adaptive_evidence" and 'output' in row.get('roles', [])) or any(
                required_name in _norm(row["column"])
                or _norm(row["column"]) in required_name
                for required_name in required_names
            )
        ]
        predicate_concepts = _concept_tokens(self.question)
        for required_column in self.required_columns:
            predicate_concepts -= _concept_tokens(required_column)
        predicate_rows = [
            row
            for row in selected_rows
            if row not in output_rows
            and ((self.config.repair_policy_mode == "adaptive_evidence" and 'filter' in row.get('roles', [])) or any(
                concept in _norm(row["column"])
                for concept in predicate_concepts
            ))
        ]
        if not predicate_rows:
            predicate_rows = [
                row for row in selected_rows if row not in output_rows
            ]
        coherent_paths: List[Dict[str, Any]] = []
        for output_row in output_rows:
            for predicate_row in predicate_rows:
                table_pair = {
                    str(output_row["table"]).lower(),
                    str(predicate_row["table"]).lower(),
                }
                for join in supported_joins:
                    join_tables = {
                        str(join["left"]).split(".", 1)[0].lower(),
                        str(join["right"]).split(".", 1)[0].lower(),
                    }
                    if table_pair != join_tables:
                        continue
                    coherent_paths.append(
                        {
                            "output_binding": (
                                f"{output_row['table']}."
                                f"{output_row['column']}"
                            ),
                            "predicate_binding": (
                                f"{predicate_row['table']}."
                                f"{predicate_row['column']}"
                            ),
                            "supported_join": {
                                key: join[key]
                                for key in (
                                    "left",
                                    "right",
                                    "overlap_count",
                                    "overlap_ratio",
                                    "support_type",
                                    "left_offset",
                                    "right_offset",
                                    "normalization_expression",
                                    "rank_score",
                                    "left_unique_ratio",
                                    "right_unique_ratio",
                                )
                                if key in join
                            },
                        }
                    )
        result = {
            "success": True,
            "evidence": selected_rows,
            "supported_joins": supported_joins,
            "coherent_paths": coherent_paths[:6],
            "searched_all_datasources": True,
            "searched_name_concepts": name_terms,
            "searched_value_terms": value_terms,
            "candidate_tables_prioritized": sorted(candidate_names),
        }
        self._build_semantic_candidates(result)
        result.update(self._candidate_summary())
        self.last_evidence = result
        return self._store_evidence(
            "find_semantic_evidence",
            args,
            _ok(result),
        )

    def _question_intent(self) -> Dict[str, Any]:
        normalized = _norm(self.question)
        aggregate = ""
        if any(
            phrase in normalized
            for phrase in (
                "how many",
                "number of",
                "count of",
                "least number",
                "most number",
                "fewest",
            )
        ):
            aggregate = "count"
        elif any(
            phrase in normalized
            for phrase in ("average", "mean")
        ):
            aggregate = "avg"
        elif any(
            phrase in normalized
            for phrase in ("total", "sum of")
        ):
            aggregate = "sum"
        elif any(
            phrase in normalized
            for phrase in ("maximum", "highest", "largest")
        ):
            aggregate = "max"
        elif any(
            phrase in normalized
            for phrase in ("minimum", "lowest", "smallest")
        ):
            aggregate = "min"
        ordering = ""
        if any(
            phrase in normalized
            for phrase in ("least", "fewest", "lowest", "minimum")
        ):
            ordering = "asc"
        elif any(
            phrase in normalized
            for phrase in ("most", "highest", "maximum", "largest")
        ):
            ordering = "desc"
        return {
            "aggregate": aggregate,
            "ordering": ordering,
            "limit": 1 if ordering else None,
            "distinct": any(
                phrase in normalized
                for phrase in ("unique", "distinct", "different")
            ),
        }

    @staticmethod
    def _column_from_reference(reference: str) -> exp.Column:
        table, column = str(reference).rsplit(".", 1)
        return exp.column(column, table=table)

    def _build_semantic_candidates(
        self,
        evidence: Dict[str, Any],
    ) -> None:
        if len(self.core.required_columns) != 1:
            return
        previous_tree, _ = _parse_sql(self.packet.normalized_sql)
        if previous_tree is None:
            return
        intent = self._question_intent()
        where = previous_tree.args.get("where")
        for path in (evidence.get("coherent_paths") or [])[:6]:
            output_reference = str(path.get("output_binding") or "")
            predicate_reference = str(
                path.get("predicate_binding") or ""
            )
            join_evidence = dict(path.get("supported_join") or {})
            if (
                "." not in output_reference
                or "." not in predicate_reference
            ):
                continue
            output_column = self._column_from_reference(output_reference)
            predicate_column = self._column_from_reference(
                predicate_reference
            )
            output_table = str(output_column.table)
            predicate_table = str(predicate_column.table)
            required_name = self.core.required_columns[0]
            candidate = exp.select(
                exp.alias_(output_column.copy(), required_name)
            ).from_(exp.to_table(output_table))

            if output_table.lower() != predicate_table.lower():
                condition = self._join_expression(
                    join_evidence,
                    {
                        output_table.lower(): output_table,
                        predicate_table.lower(): predicate_table,
                    },
                )
                if condition is None:
                    continue
                candidate = candidate.join(
                    exp.to_table(predicate_table),
                    on=condition,
                    join_type="INNER",
                )

            if where is not None:
                predicate = where.this.copy()
                predicate_columns = list(predicate.find_all(exp.Column))
                best_columns = [
                    column
                    for column in predicate_columns
                    if (
                        _tokens(column.name)
                        & _tokens(predicate_column.name)
                    )
                ]
                targets = (
                    best_columns
                    if best_columns
                    else predicate_columns
                    if len(predicate_columns) == 1
                    else []
                )
                for column in targets:
                    column.replace(predicate_column.copy())
                referenced_tables = {
                    str(column.table or "").lower()
                    for column in predicate.find_all(exp.Column)
                    if str(column.table or "")
                }
                if referenced_tables <= {
                    output_table.lower(),
                    predicate_table.lower(),
                }:
                    candidate = candidate.where(predicate)
                elif not intent.get("aggregate"):
                    continue
            elif not intent.get("aggregate"):
                continue

            aggregate = str(intent.get("aggregate") or "")
            if aggregate == "count":
                measure = exp.Count(this=predicate_column.copy())
                candidate = candidate.group_by(output_column.copy())
                candidate = candidate.order_by(
                    exp.Ordered(
                        this=measure,
                        desc=intent.get("ordering") == "desc",
                    )
                )
            elif aggregate in {"sum", "avg", "max", "min"}:
                function_class = {
                    "sum": exp.Sum,
                    "avg": exp.Avg,
                    "max": exp.Max,
                    "min": exp.Min,
                }[aggregate]
                aggregate_expression = function_class(
                    this=predicate_column.copy()
                )
                candidate.set(
                    "expressions",
                    [
                        exp.alias_(
                            aggregate_expression,
                            required_name,
                        )
                    ],
                )
            elif previous_tree.args.get("distinct") or intent.get(
                "distinct"
            ):
                candidate = candidate.distinct()

            if intent.get("limit"):
                candidate = candidate.limit(int(intent["limit"]))
            self._register_candidate(
                candidate.sql(dialect="duckdb"),
                source_tool="build_semantic_repair_plan",
                operation=(
                    f"semantic_{aggregate}_plan"
                    if aggregate
                    else "semantic_binding_plan"
                ),
                confidence="high",
                evidence={
                    "output_binding": output_reference,
                    "predicate_binding": predicate_reference,
                    "supported_join": join_evidence,
                    "intent": intent,
                },
                rank_score=80.0
                + float(join_evidence.get("rank_score") or 0.0),
            )

    def build_semantic_repair_plan(self) -> Dict[str, Any]:
        terms = sorted(
            {
                *self.core.required_columns,
                *_concept_tokens(self.question),
            }
        )[:16]
        response = self.find_semantic_evidence(terms, [])
        payload = _tool_payload(response)
        tree, _ = _parse_sql(self.packet.normalized_sql)
        if tree is not None:
            diagnostics = ast_diagnostics(
                self.packet.normalized_sql,
                list(self.core.schema_context.get("tables") or []),
                self.core.required_columns,
            )
            self._build_dirty_column_candidates(tree, diagnostics)
        payload["intent_contract"] = self._question_intent()
        payload.update(self._candidate_summary())
        return _err(payload) if response.get("isError") else _ok(payload)

    def _resolve_frame(
        self,
        table_name: str,
    ) -> tuple[Optional[str], Optional[pd.DataFrame]]:
        for name, frame in self._load_frames().items():
            if name.lower() == str(table_name).lower():
                return name, frame
        return None, None

    def verify_join_path(
        self,
        left_table: str,
        left_column: str,
        right_table: str,
        right_column: str,
    ) -> Dict[str, Any]:
        args = {
            "left_table": left_table,
            "left_column": left_column,
            "right_table": right_table,
            "right_column": right_column,
        }
        exhausted = self._consume_evidence_budget(
            "verify_join_path",
            args,
        )
        if exhausted:
            return exhausted
        left_name, left = self._resolve_frame(left_table)
        right_name, right = self._resolve_frame(right_table)
        if left is None or right is None:
            response = _err(
                {
                    "success": False,
                    "error_type": "repair_table_not_found",
                    "available_tables": sorted(self._load_frames()),
                }
            )
            return self._store_evidence(
                "verify_join_path",
                args,
                response,
            )
        if left_column not in left.columns or right_column not in right.columns:
            response = _err(
                {
                    "success": False,
                    "error_type": "repair_column_not_found",
                    "left_columns": list(map(str, left.columns)),
                    "right_columns": list(map(str, right.columns)),
                }
            )
            return self._store_evidence(
                "verify_join_path",
                args,
                response,
            )
        left_values = {
            _join_norm(value)
            for value in left[left_column].dropna().head(2000).tolist()
            if _join_norm(value)
        }
        right_values = {
            _join_norm(value)
            for value in right[right_column].dropna().head(2000).tolist()
            if _join_norm(value)
        }
        overlap = left_values & right_values
        overlap_ratio = len(overlap) / max(
            1,
            min(len(left_values), len(right_values)),
        )
        # Exact equality-join size is sum(freq_left * freq_right). Do not
        # materialize a potentially quadratic many-to-many diagnostic join.
        left_counts = Counter(value for value in left[left_column].map(_join_norm) if value)
        right_counts = Counter(value for value in right[right_column].map(_join_norm) if value)
        join_rows = sum(count * right_counts[key] for key, count in left_counts.items())
        fan_out = join_rows / max(1, min(len(left), len(right)))
        support = (
            "high"
            if len(overlap) >= 2 and overlap_ratio >= 0.6
            else "medium"
            if overlap
            else "none"
        )
        format_evidence = None
        if not overlap:
            format_evidence = _format_join_evidence(
                left[left_column],
                left_column,
                right[right_column],
                right_column,
                left_name, right_name,
            )
            if format_evidence:
                support = "high"
                fan_out = format_evidence['join_rows'] / max(1, min(len(left), len(right)))
        result = {
            "success": True,
            "left": f"{left_name}.{left_column}",
            "right": f"{right_name}.{right_column}",
            "left_distinct": len(left_values),
            "right_distinct": len(right_values),
            "overlap_count": len(overlap),
            "overlap_ratio": round(overlap_ratio, 4),
            "join_rows": int(join_rows),
            "fan_out": round(fan_out, 4),
            "left_null_rate": round(
                float(left[left_column].isna().mean()),
                4,
            ),
            "right_null_rate": round(
                float(right[right_column].isna().mean()),
                4,
            ),
            "support": support,
            "overlap_samples": sorted(overlap)[:5],
        }
        if format_evidence:
            result.update(format_evidence)
            result['support'] = support
        if support != "high":
            result["supported_alternatives"] = self._join_alternatives(
                exclude={
                    (
                        str(left_name).lower(),
                        str(left_column).lower(),
                        str(right_name).lower(),
                        str(right_column).lower(),
                    ),
                    (
                        str(right_name).lower(),
                        str(right_column).lower(),
                        str(left_name).lower(),
                        str(left_column).lower(),
                    ),
                }
            )
        generated = self._repair_join_candidates(
            source_tool="verify_join_path",
        )
        result["generated_candidate_count"] = len(generated)
        result.update(self._candidate_summary())
        self.last_evidence = result
        return self._store_evidence(
            "verify_join_path",
            args,
            _ok(result),
        )

    def _measure_join(
        self,
        left_table: str,
        left_column: str,
        right_table: str,
        right_column: str,
    ) -> Dict[str, Any]:
        left_name, left = self._resolve_frame(left_table)
        right_name, right = self._resolve_frame(right_table)
        if (
            left is None
            or right is None
            or left_column not in left.columns
            or right_column not in right.columns
        ):
            return {
                "left": f"{left_table}.{left_column}",
                "right": f"{right_table}.{right_column}",
                "support": "unknown",
            }
        left_values = {
            _join_norm(value)
            for value in left[left_column].dropna().head(2000).tolist()
            if _join_norm(value)
        }
        right_values = {
            _join_norm(value)
            for value in right[right_column].dropna().head(2000).tolist()
            if _join_norm(value)
        }
        overlap = left_values & right_values
        result: Dict[str, Any] = {
            "left": f"{left_name}.{left_column}",
            "right": f"{right_name}.{right_column}",
            "left_dtype": str(left[left_column].dtype),
            "right_dtype": str(right[right_column].dtype),
            "overlap_count": len(overlap),
            "overlap_ratio": round(
                len(overlap)
                / max(1, min(len(left_values), len(right_values))),
                4,
            ),
            "support": "supported" if overlap else "none",
        }
        if not overlap:
            formatting = _format_join_evidence(
                left[left_column],
                left_column,
                right[right_column],
                right_column,
                left_name, right_name,
            )
            if formatting:
                result.update(formatting)
        return result

    def _repair_join_candidates(
        self,
        *,
        source_tool: str,
        type_safe: bool = False,
    ) -> List[Dict[str, Any]]:
        tree, _ = _parse_sql(self.packet.normalized_sql)
        if tree is None:
            return []
        tables = list(tree.find_all(exp.Table))
        if not tables:
            return []
        alias_to_physical: Dict[str, str] = {}
        physical_to_alias: Dict[str, str] = {}
        for table in tables:
            name = str(table.name or "")
            alias = str(table.alias_or_name or name)
            alias_to_physical[alias.lower()] = name
            alias_to_physical[name.lower()] = name
            physical_to_alias[name.lower()] = alias

        from_table = tables[0]
        connected = {str(from_table.name or "").lower()}
        generated: List[Dict[str, Any]] = []
        joins = list(tree.args.get("joins") or [])
        for join_index, join in enumerate(joins):
            joined_table_node = join.this.find(exp.Table)
            joined_table = (
                str(joined_table_node.name or "")
                if joined_table_node is not None
                else ""
            )
            on = join.args.get("on")
            equalities = list(on.find_all(exp.EQ)) if on is not None else []
            failed_pairs: set[tuple[str, str, str, str]] = set()
            for equality_index, equality in enumerate(equalities):
                if not (
                    isinstance(equality.left, exp.Column)
                    and isinstance(equality.right, exp.Column)
                ):
                    continue
                left_table = alias_to_physical.get(
                    str(equality.left.table or "").lower(),
                    str(equality.left.table or ""),
                )
                right_table = alias_to_physical.get(
                    str(equality.right.table or "").lower(),
                    str(equality.right.table or ""),
                )
                measurement = self._measure_join(
                    left_table,
                    str(equality.left.name),
                    right_table,
                    str(equality.right.name),
                )
                if measurement.get("support_type") == (
                    "format_normalized_key_overlap"
                ):
                    candidate_tree = tree.copy()
                    candidate_joins = list(
                        candidate_tree.args.get("joins") or []
                    )
                    condition = self._join_expression(
                        measurement,
                        physical_to_alias,
                    )
                    if condition is not None:
                        copied_on = candidate_joins[join_index].args['on']
                        copied_equality = list(copied_on.find_all(exp.EQ))[equality_index]
                        if copied_equality is copied_on:
                            candidate_joins[join_index].set('on', condition)
                        else:
                            copied_equality.replace(condition)
                        candidate_tree.set("joins", candidate_joins)
                        candidate = self._register_candidate(
                            candidate_tree.sql(dialect="duckdb"),
                            source_tool=source_tool,
                            operation="normalize_join_keys",
                            confidence="high",
                            evidence=measurement,
                            rank_score=90.0
                            + float(
                                measurement.get("overlap_ratio") or 0.0
                            )
                            * 10.0,
                        )
                        if candidate:
                            generated.append(candidate)
                if type_safe and measurement.get("overlap_count"):
                    left_ref = equality.left.copy()
                    right_ref = equality.right.copy()
                    cast_condition = exp.EQ(
                        this=exp.TryCast(
                            this=left_ref,
                            to=exp.DataType.build("VARCHAR"),
                        ),
                        expression=exp.TryCast(
                            this=right_ref,
                            to=exp.DataType.build("VARCHAR"),
                        ),
                    )
                    candidate_tree = tree.copy()
                    candidate_joins = list(
                        candidate_tree.args.get("joins") or []
                    )
                    copied_on = candidate_joins[join_index].args['on']
                    copied_equality = list(copied_on.find_all(exp.EQ))[equality_index]
                    if copied_equality is copied_on:
                        candidate_joins[join_index].set('on', cast_condition)
                    else:
                        copied_equality.replace(cast_condition)
                    candidate_tree.set("joins", candidate_joins)
                    candidate = self._register_candidate(
                        candidate_tree.sql(dialect="duckdb"),
                        source_tool=source_tool,
                        operation="type_safe_join",
                        confidence="medium",
                        evidence=measurement,
                        rank_score=70.0
                        + float(
                            measurement.get("overlap_ratio") or 0.0
                        )
                        * 10.0,
                    )
                    if candidate:
                        generated.append(candidate)
                if measurement.get("support") != "supported":
                    failed_pairs.add(
                        (
                            left_table.lower(),
                            str(equality.left.name).lower(),
                            right_table.lower(),
                            str(equality.right.name).lower(),
                        )
                    )

            # Changing a whole compound ON could silently discard tenant or
            # validity predicates. Leave complex relationship changes to review.
            if failed_pairs and joined_table and isinstance(on, exp.EQ):
                alternatives = self._join_alternatives(
                    exclude={
                        *failed_pairs,
                        *{
                            (right, right_col, left, left_col)
                            for left, left_col, right, right_col in failed_pairs
                        },
                    },
                    connect_table=joined_table.lower(),
                    connect_to=connected,
                )
                for alternative in alternatives[:4]:
                    candidate_tree = tree.copy()
                    candidate_joins = list(
                        candidate_tree.args.get("joins") or []
                    )
                    condition = self._join_expression(
                        alternative,
                        physical_to_alias,
                    )
                    if condition is None:
                        continue
                    candidate_joins[join_index].set("on", condition)
                    candidate_tree.set("joins", candidate_joins)
                    candidate = self._register_candidate(
                        candidate_tree.sql(dialect="duckdb"),
                        source_tool=source_tool,
                        operation="replace_unsupported_join",
                        confidence="medium",
                        evidence=alternative,
                        rank_score=float(
                            alternative.get("rank_score") or 0.0
                        ),
                    )
                    if candidate:
                        generated.append(candidate)
            if joined_table:
                connected.add(joined_table.lower())
        if type_safe:
            combined_tree = tree.copy()
            combined_changes: List[Dict[str, Any]] = []
            for equality in list(combined_tree.find_all(exp.EQ)):
                if not (
                    isinstance(equality.left, exp.Column)
                    and isinstance(equality.right, exp.Column)
                ):
                    continue
                left_table = alias_to_physical.get(
                    str(equality.left.table or "").lower(),
                    str(equality.left.table or ""),
                )
                right_table = alias_to_physical.get(
                    str(equality.right.table or "").lower(),
                    str(equality.right.table or ""),
                )
                measurement = self._measure_join(
                    left_table,
                    str(equality.left.name),
                    right_table,
                    str(equality.right.name),
                )
                replacement: Optional[exp.Expression] = None
                if measurement.get("support_type") == (
                    "format_normalized_key_overlap"
                ):
                    replacement = self._join_expression(
                        measurement,
                        physical_to_alias,
                    )
                elif (
                    measurement.get("overlap_count")
                    and measurement.get("left_dtype")
                    != measurement.get("right_dtype")
                ):
                    replacement = exp.EQ(
                        this=exp.TryCast(
                            this=equality.left.copy(),
                            to=exp.DataType.build("VARCHAR"),
                        ),
                        expression=exp.TryCast(
                            this=equality.right.copy(),
                            to=exp.DataType.build("VARCHAR"),
                        ),
                    )
                if replacement is not None:
                    equality.replace(replacement)
                    combined_changes.append(measurement)
            if combined_changes:
                candidate = self._register_candidate(
                    combined_tree.sql(dialect="duckdb"),
                    source_tool=source_tool,
                    operation="normalize_all_join_operands",
                    confidence="high",
                    evidence={"join_changes": combined_changes},
                    rank_score=120.0,
                )
                if candidate:
                    generated.append(candidate)
        return generated

    def repair_join_path(self) -> Dict[str, Any]:
        args = {"sql": self.packet.normalized_sql}
        exhausted = self._consume_evidence_budget(
            "repair_join_path",
            args,
        )
        if exhausted:
            return exhausted
        generated = self._repair_join_candidates(
            source_tool="repair_join_path",
        )
        result = {
            "success": True,
            "generated_candidate_count": len(generated),
            **self._candidate_summary(),
        }
        self.last_evidence = result
        return self._store_evidence(
            "repair_join_path",
            args,
            _ok(result),
        )

    def repair_type_mismatch(self) -> Dict[str, Any]:
        args = {"sql": self.packet.normalized_sql}
        exhausted = self._consume_evidence_budget(
            "repair_type_mismatch",
            args,
        )
        if exhausted:
            return exhausted
        generated = self._repair_join_candidates(
            source_tool="repair_type_mismatch",
            type_safe=True,
        )
        result = {
            "success": True,
            "execution_error": self.packet.execution_error,
            "generated_candidate_count": len(generated),
            **self._candidate_summary(),
        }
        self.last_evidence = result
        return self._store_evidence(
            "repair_type_mismatch",
            args,
            _ok(result),
        )

    def _join_alternatives(
        self,
        *,
        exclude: set[tuple[str, str, str, str]],
        focus_tables: Optional[set[str]] = None,
        connect_table: str = "",
        connect_to: Optional[set[str]] = None,
    ) -> List[Dict[str, Any]]:
        frames = self._load_frames()
        value_sets: Dict[tuple[str, str], set[str]] = {}
        series_by_key: Dict[tuple[str, str], pd.Series] = {}
        for table_name, frame in frames.items():
            for column in frame.columns:
                values = {
                    _join_norm(value)
                    for value in frame[column].dropna().head(2000).tolist()
                    if _join_norm(value)
                }
                if values:
                    value_sets[(table_name, str(column))] = values
                    series_by_key[(table_name, str(column))] = frame[
                        column
                    ]
        candidates: List[tuple[float, Dict[str, Any]]] = []
        items = list(value_sets.items())
        for index, ((left_table, left_column), left_values) in enumerate(
            items
        ):
            for (
                (right_table, right_column),
                right_values,
            ) in items[index + 1 :]:
                if left_table == right_table:
                    continue
                pair_tables = {
                    left_table.lower(),
                    right_table.lower(),
                }
                if (
                    connect_table
                    and connect_table.lower() not in pair_tables
                ):
                    continue
                if (
                    connect_to
                    and not (
                        pair_tables - {connect_table.lower()}
                    )
                    & {name.lower() for name in connect_to}
                ):
                    continue
                if focus_tables and not {
                    left_table.lower(),
                    right_table.lower(),
                } & focus_tables:
                    continue
                key = (
                    left_table.lower(),
                    left_column.lower(),
                    right_table.lower(),
                    right_column.lower(),
                )
                if key in exclude:
                    continue
                overlap = left_values & right_values
                format_evidence = None
                if not overlap:
                    format_evidence = _format_join_evidence(
                        series_by_key[(left_table, left_column)],
                        left_column,
                        series_by_key[(right_table, right_column)],
                        right_column,
                        left_table, right_table,
                    )
                    if not format_evidence:
                        continue
                ratio = (
                    len(overlap)
                    / max(
                        1,
                        min(len(left_values), len(right_values)),
                    )
                    if overlap
                    else float(format_evidence["overlap_ratio"])
                )
                overlap_count = (
                    len(overlap)
                    if overlap
                    else int(format_evidence["overlap_count"])
                )
                name_similarity = len(
                    _tokens(left_column) & _tokens(right_column)
                )
                left_non_null = max(
                    1,
                    int(
                        series_by_key[
                            (left_table, left_column)
                        ].notna().sum()
                    ),
                )
                right_non_null = max(
                    1,
                    int(
                        series_by_key[
                            (right_table, right_column)
                        ].notna().sum()
                    ),
                )
                uniqueness = min(
                    len(left_values) / left_non_null,
                    len(right_values) / right_non_null,
                )
                key_score = (
                    int(_is_key_like(left_column))
                    + int(_is_key_like(right_column))
                )
                score = (
                    ratio * 10
                    + min(overlap_count, 20) / 10
                    + name_similarity * 3
                    + uniqueness * 4
                    + key_score * 2
                )
                row = {
                    "left": f"{left_table}.{left_column}",
                    "right": f"{right_table}.{right_column}",
                    "overlap_count": overlap_count,
                    "overlap_ratio": round(ratio, 4),
                    "overlap_samples": (
                        sorted(overlap)[:3]
                        if overlap
                        else format_evidence["overlap_samples"][:3]
                    ),
                    "support_type": (
                        "raw_value_overlap"
                        if overlap
                        else "format_normalized_key_overlap"
                    ),
                    "rank_score": round(score, 4),
                    "left_unique_ratio": round(
                        len(left_values) / left_non_null,
                        4,
                    ),
                    "right_unique_ratio": round(
                        len(right_values) / right_non_null,
                        4,
                    ),
                }
                if format_evidence:
                    row.update(format_evidence)
                candidates.append(
                    (
                        score,
                        row,
                    )
                )
        candidates.sort(key=lambda item: item[0], reverse=True)
        if self.config.repair_policy_mode == "adaptive_evidence":
            from ..core.repair_policy import rank_role_joins
            return rank_role_joins(self, [row for _, row in candidates])
        return [row for _, row in candidates[:5]]

    @staticmethod
    def _flatten_and(node: exp.Expression) -> List[exp.Expression]:
        if isinstance(node, exp.And):
            return [
                *RepairToolContext._flatten_and(node.left),
                *RepairToolContext._flatten_and(node.right),
            ]
        return [node]

    @staticmethod
    def _count_query(sql: str) -> str:
        return f"SELECT COUNT(*) AS _repair_count FROM ({sql}) AS _repair_probe"

    def _query_count(self, sql: str) -> Optional[int]:
        try:
            payload = execute_sql_payload(
                self.datasource_specs,
                self._count_query(sql),
            )
            rows = payload.get("data") or []
            if rows:
                return int(next(iter(rows[0].values())))
        except Exception:
            return None
        return None

    @staticmethod
    def _stage_query(tree: exp.Expression) -> exp.Expression:
        candidate = tree.copy()
        if isinstance(candidate, exp.Select):
            candidate.set("expressions", [exp.Literal.number(1)])
            for key in (
                "distinct",
                "group",
                "having",
                "qualify",
                "order",
                "limit",
                "offset",
            ):
                candidate.set(key, None)
        return candidate

    def _join_evidence_without_budget(
        self,
        left: exp.Column,
        right: exp.Column,
    ) -> Dict[str, Any]:
        left_name, left_frame = self._resolve_frame(str(left.table or ""))
        right_name, right_frame = self._resolve_frame(str(right.table or ""))
        if left_frame is None or right_frame is None:
            return {
                "left": left.sql(),
                "right": right.sql(),
                "support": "unknown",
            }
        left_col = str(left.name)
        right_col = str(right.name)
        if left_col not in left_frame or right_col not in right_frame:
            return {
                "left": left.sql(),
                "right": right.sql(),
                "support": "unknown",
            }
        left_values = {
            _join_norm(value)
            for value in left_frame[left_col].dropna().head(2000).tolist()
            if _join_norm(value)
        }
        right_values = {
            _join_norm(value)
            for value in right_frame[right_col].dropna().head(2000).tolist()
            if _join_norm(value)
        }
        overlap = left_values & right_values
        return {
            "left": f"{left_name}.{left_col}",
            "right": f"{right_name}.{right_col}",
            "overlap_count": len(overlap),
            "overlap_ratio": round(
                len(overlap)
                / max(1, min(len(left_values), len(right_values))),
                4,
            ),
            "support": "supported" if overlap else "none",
        }

    def explain_empty_result(self, sql: str) -> Dict[str, Any]:
        args = {"sql": str(sql or self.packet.normalized_sql)}
        exhausted = self._consume_evidence_budget(
            "explain_empty_result",
            args,
        )
        if exhausted:
            return exhausted
        response = self._explain_empty_result(args["sql"])
        payload = _tool_payload(response)
        if payload.get("success"):
            generated: List[Dict[str, Any]] = []
            if str(payload.get("first_zero_stage") or "").startswith(
                "join_"
            ):
                generated = self._repair_join_candidates(
                    source_tool="explain_empty_result",
                )
            payload["generated_candidate_count"] = len(generated)
            payload.update(self._candidate_summary())
            response = _ok(payload)
        self.last_evidence = payload
        return self._store_evidence(
            "explain_empty_result",
            args,
            response,
        )

    def _required_join_normalization(
        self,
        sql: str,
    ) -> Optional[Dict[str, Any]]:
        joins: List[Dict[str, Any]] = []
        if self.last_evidence.get("support_type") == (
            "format_normalized_key_overlap"
        ):
            joins.append(self.last_evidence)
        for path in self.last_evidence.get("coherent_paths") or []:
            join = path.get("supported_join") or {}
            if join.get("support_type") == (
                "format_normalized_key_overlap"
            ):
                joins.append(join)
        if not joins:
            return None
        tree, _ = _parse_sql(sql)
        if tree is None:
            return None
        aliases: Dict[str, str] = {}
        for table in tree.find_all(exp.Table):
            name = str(table.name or "")
            alias = str(table.alias_or_name or name)
            aliases[alias.lower()] = name.lower()
            aliases[name.lower()] = name.lower()

        def reference(column: exp.Column) -> str:
            table = aliases.get(
                str(column.table or "").lower(),
                str(column.table or "").lower(),
            )
            return f"{table}.{str(column.name).lower()}"

        raw_pairs: set[frozenset[str]] = set()
        for equality in tree.find_all(exp.EQ):
            if isinstance(equality.left, exp.Column) and isinstance(
                equality.right,
                exp.Column,
            ):
                raw_pairs.add(
                    frozenset(
                        {
                            reference(equality.left),
                            reference(equality.right),
                        }
                    )
                )
        for join in joins:
            expected_pair = frozenset(
                {
                    str(join.get("left") or "").lower(),
                    str(join.get("right") or "").lower(),
                }
            )
            if expected_pair in raw_pairs:
                return join
        return None

    def _explain_empty_result(self, sql: str) -> Dict[str, Any]:
        tree, parse_error = _parse_sql(sql)
        if tree is None:
            return _err(
                {
                    "success": False,
                    "error_type": "sql_parse_error",
                    "error": parse_error,
                }
            )
        stages: List[Dict[str, Any]] = []
        stage_tree = self._stage_query(tree)
        where = stage_tree.args.get("where")
        joins = list(stage_tree.args.get("joins") or [])
        stage_tree.set("where", None)
        stage_tree.set("joins", [])
        stages.append(
            {
                "stage": "base_from",
                "row_count": self._query_count(
                    stage_tree.sql(dialect="duckdb")
                ),
            }
        )
        for index, join in enumerate(joins[:6], start=1):
            current_joins = list(stage_tree.args.get("joins") or [])
            stage_tree.set("joins", [*current_joins, join.copy()])
            stages.append(
                {
                    "stage": f"join_{index}",
                    "join": join.sql(dialect="duckdb"),
                    "row_count": self._query_count(
                        stage_tree.sql(dialect="duckdb")
                    ),
                }
            )
        if where is not None:
            predicates = self._flatten_and(where.this)
            combined: Optional[exp.Expression] = None
            for index, predicate in enumerate(predicates[:6], start=1):
                combined = (
                    predicate.copy()
                    if combined is None
                    else exp.and_(combined, predicate.copy())
                )
                candidate = stage_tree.copy()
                candidate.set("where", exp.Where(this=combined))
                stages.append(
                    {
                        "stage": f"predicate_{index}",
                        "predicate": predicate.sql(dialect="duckdb"),
                        "row_count": self._query_count(
                            candidate.sql(dialect="duckdb")
                        ),
                    }
                )
        stages.append(
            {"stage": "original", "row_count": self._query_count(sql)}
        )
        joins: List[Dict[str, Any]] = []
        for equality in tree.find_all(exp.EQ):
            if isinstance(equality.left, exp.Column) and isinstance(
                equality.right,
                exp.Column,
            ):
                joins.append(
                    self._join_evidence_without_budget(
                        equality.left,
                        equality.right,
                    )
                )
        first_zero = ""
        previous_count: Optional[int] = None
        for stage in stages:
            current_count = stage.get("row_count")
            if (
                current_count == 0
                and (previous_count is None or previous_count > 0)
            ):
                first_zero = str(stage.get("stage") or "")
                break
            if isinstance(current_count, int):
                previous_count = current_count
        return _ok(
            {
                "success": True,
                "stages": stages,
                "join_evidence": joins[:6],
                "first_zero_stage": first_zero,
                "recommended_change": (
                    "change_join_path"
                    if first_zero.startswith("join_")
                    else "change_predicate"
                    if first_zero.startswith("predicate_")
                    else "change_datasource"
                    if first_zero == "base_from"
                    else "review_query_semantics"
                ),
            }
        )

    def submit_repair(
        self,
        sql: str,
        failure_hypothesis: str,
        changed_assumptions: Any,
    ) -> Dict[str, Any]:
        return self._submit_sql(
            sql,
            failure_hypothesis,
            changed_assumptions,
            selected_source="claude_repair",
        )

    def submit_candidate(
        self,
        candidate_id: str,
        failure_hypothesis: str,
        changed_assumption: Any,
    ) -> Dict[str, Any]:
        candidate = self.repair_candidates.get(str(candidate_id or ""))
        if not candidate:
            return _err(
                {
                    "success": False,
                    "error_type": "repair_candidate_not_found",
                    "available_candidate_ids": list(
                        self.repair_candidates
                    ),
                    "instruction": (
                        "Use the exact recommended_candidate_id returned "
                        "by the evidence tool."
                    ),
                }
            )
        response = self._submit_sql(
            str(candidate.get("sql") or ""),
            failure_hypothesis,
            changed_assumption,
            selected_source="claude_candidate_repair",
            candidate_id=str(candidate_id),
        )
        payload = _tool_payload(response)
        payload["candidate_id"] = str(candidate_id)
        payload["candidate_operation"] = candidate.get("operation")
        return _err(payload) if response.get("isError") else _ok(payload)

    def _submit_sql(
        self,
        sql: str,
        failure_hypothesis: str,
        changed_assumptions: Any,
        *,
        selected_source: str,
        candidate_id: str = "",
    ) -> Dict[str, Any]:
        normalized_assumptions = (
            [changed_assumptions.strip()]
            if isinstance(changed_assumptions, str)
            and changed_assumptions.strip()
            else [
                str(item).strip()
                for item in (changed_assumptions or [])
                if str(item).strip()
            ]
        )
        evidence_tools = [
            name
            for name in self.allowed_tools
            if name not in {"submit_candidate", "submit_repair"}
        ]
        if evidence_tools and self.evidence_calls <= 0:
            return _err(
                {
                    "success": False,
                    "error_type": "repair_evidence_required",
                    "allowed_evidence_tools": evidence_tools,
                    "instruction": (
                        "Collect one runtime evidence result before "
                        "submitting a semantic repair."
                    ),
                }
            )
        if (
            not str(failure_hypothesis or "").strip()
            or not normalized_assumptions
        ):
            return _err(
                {
                    "success": False,
                    "error_type": "missing_repair_hypothesis",
                }
            )
        self.proposal_count += 1
        submitted_sql, submission_normalizations = (
            normalize_qualified_identifiers(
                sql,
                list(self.core.schema_context.get("tables") or []),
            )
        )
        fingerprint = sql_fingerprint(submitted_sql)
        if fingerprint in self.submitted_fingerprints:
            return _err(
                {
                    "success": False,
                    "error_type": "unchanged_repair_sql",
                    "evidence_already_collected": self.evidence_calls > 0,
                    "remaining_unique_submissions": max(
                        0,
                        int(self.config.repair_max_submissions)
                        - self.submission_count,
                    ),
                    "instruction": (
                        "Do not call evidence again. Change the SQL AST and "
                        "the failed assumption before submitting again."
                    ),
                }
            )
        self.submitted_fingerprints.append(fingerprint)
        diagnostics = ast_diagnostics(
            submitted_sql,
            list(self.core.schema_context.get("tables") or []),
            self.core.required_columns,
        )
        if (
            not diagnostics.get("parseable")
            or not diagnostics.get("safe_read_only")
            or diagnostics.get("blocking_issues")
            or diagnostics.get("unexpected_output_names")
        ):
            self.static_rejection_count += 1
            return _err(
                {
                    "success": False,
                    "error_type": "repair_static_validation_failed",
                    "diagnostics": diagnostics,
                }
            )
        required_normalization = self._required_join_normalization(
            submitted_sql
        )
        if required_normalization:
            self.static_rejection_count += 1
            return _err(
                {
                    "success": False,
                    "error_type": "repair_unsupported_raw_join",
                    "required_normalization_expression": (
                        required_normalization.get(
                            "normalization_expression"
                        )
                    ),
                    "evidence": required_normalization,
                    "instruction": (
                        "The evidence proves raw key equality has no "
                        "overlap. Use the required normalization expression "
                        "verbatim in the next SQL submission."
                    ),
                }
            )
        if self.submission_count >= max(
            1,
            int(self.config.repair_max_submissions),
        ):
            return _err(
                {
                    "success": False,
                    "error_type": "repair_budget_exhausted",
                    "valid_execution_submissions": self.submission_count,
                    "proposal_count": self.proposal_count,
                }
            )
        self.submission_count += 1
        response = self.core.execute_sql(submitted_sql)
        payload = _tool_payload(response)
        success = bool(
            payload.get("success")
            and self.core.last_success
            and int(self.core.last_success.get("row_count") or 0) > 0
        )
        if success and self.config.repair_policy_mode == "adaptive_evidence":
            from ..core.repair_policy import public_result_checks
            reasons, checks = public_result_checks({"query_result_data": self.core.last_success},
                self.semantic_context, contract_mode=self.output_contract_mode)
            from ..core.semantic_observations import activity_review_reasons, saved_activity
            current = {"last_sql": submitted_sql, "sql_history": self.core.sql_history}
            reasons.extend(activity_review_reasons(current))
            checks["semantic_observations"] = saved_activity(current)
            if reasons:
                success = False
                payload.update(success=False, error_type="public_result_validation_failed", public_checks=checks)
                self.core.last_error = json.dumps(checks, default=str)
        result: Dict[str, Any] = {
            "success": success,
            "sql": submitted_sql,
            "failure_hypothesis": failure_hypothesis,
            "changed_assumptions": normalized_assumptions,
            "submission_normalizations": submission_normalizations,
            "diagnostics": diagnostics,
            "submission_count": self.submission_count,
            "proposal_count": self.proposal_count,
            "candidate_id": candidate_id,
            "public_checks": payload.get("public_checks", {}),
        }
        if success:
            self.selected_source = selected_source
            result.update(
                {
                    "columns": list(
                        self.core.last_success.get("columns") or []
                    ),
                    "row_count": int(
                        self.core.last_success.get("row_count") or 0
                    ),
                    "preview": list(
                        self.core.last_success.get("data") or []
                    )[: self.config.preview_rows],
                }
            )
            return _ok(result)
        self.core.last_success = None
        result.update(
            {
                "error_type": payload.get("error_type")
                or "repair_execution_failed",
                "error": payload.get("error") or self.core.last_error,
            }
        )
        if (int(payload.get("row_count") or 0) == 0 if self.config.repair_policy_mode == "legacy"
                else payload.get("row_count") == 0):
            result["empty_result"] = True
            result["empty_diagnosis"] = _tool_payload(
                self._explain_empty_result(sql)
            )
        return _err(result)

    def result_payload(self) -> Dict[str, Any]:
        success = self.core.last_success or {}
        return {
            "success": bool(success),
            "final_answer": "",
            "last_sql": str(success.get("sql") or self.core.last_sql or ""),
            "query_result_data": (
                {
                    "data": list(success.get("data") or []),
                    "columns": list(success.get("columns") or []),
                    "row_count": int(success.get("row_count") or 0),
                }
                if success
                else None
            ),
            "error": "" if success else self.core.last_error,
            "sql_history": list(self.core.sql_history),
            "tool_call_history": list(self.core.tool_call_history),
            "semantic_judge_history": [],
            "resolved_tool_policy": "repair_evidence_v2",
            "repair_failure_class": self.packet.failure_class,
            "repair_trigger_reason": list(self.escalation_reasons),
            "mechanical_repair_applied": self.mechanical_repair_applied,
            "repair_evidence_calls": self.evidence_calls,
            "repair_submission_count": self.submission_count,
            "repair_proposal_count": self.proposal_count,
            "repair_static_rejection_count": self.static_rejection_count,
            "repair_candidate_count": len(self.repair_candidates),
            "repair_candidate_ids": list(self.repair_candidates),
            "repair_evidence_history": list(self.evidence_history),
            "repair_sql_changed": bool(
                success
                and canonical_sql(str(success.get("sql") or ""))
                != canonical_sql(self.packet.previous_sql)
            ),
            "repair_selected_source": self.selected_source,
            "repair_policy_mode": self.config.repair_policy_mode,
            "semantic_review_acceptance": getattr(self, "semantic_review_acceptance", {}),
            "empty_result_reviewed": self.selected_source == "reviewed_empty_result",
            "empty_result_rationale": getattr(self, "empty_result_rationale", ""),
            "repair_recovery_status": (
                "recovered" if success else "not_recovered"
            ),
        }


def build_repair_mcp_server(context: RepairToolContext) -> Any:
    @tool("accept_observed_result",
          "Retain a nonempty result after reviewing a concrete soft source observation. "
          "Explain why the observed spelling or no-op is intentional. Cannot override hard output constraints.",
          {"rationale": str})
    async def accept_observed_result(args: Dict[str, Any]) -> Dict[str, Any]:
        response = context.accept_observed_result(str(args.get("rationale") or ""))
        return context.core.record_tool_call("accept_observed_result", args, response)

    @tool("inspect_repair_evidence",
          "Inspect failed expressions, grouping, public result violations, or bounded source samples. "
          "focus is failure or source_search. Observations do not authorize changing business semantics.",
          {"focus": str})
    async def inspect_repair_evidence(args: Dict[str, Any]) -> Dict[str, Any]:
        response = context.inspect_repair_evidence(str(args.get("focus") or "failure"))
        return context.core.record_tool_call("inspect_repair_evidence", args, response)

    @tool("accept_empty_result",
          "After explain_empty_result, explicitly accept a legitimate empty population without changing SQL. "
          "Requires rationale grounded in the question and measured evidence; public constraints are rechecked.",
          {"rationale": str})
    async def accept_empty_result(args: Dict[str, Any]) -> Dict[str, Any]:
        response = context.accept_empty_result(str(args.get("rationale") or ""))
        return context.core.record_tool_call("accept_empty_result", args, response)

    @tool(
        "repair_bindings",
        (
            "Diagnose unknown, misbound, or contract-breaking columns and "
            "build statically validated candidate repairs."
        ),
        {},
    )
    async def repair_bindings(args: Dict[str, Any]) -> Dict[str, Any]:
        response = context.repair_bindings()
        return context.core.record_tool_call(
            "repair_bindings",
            args,
            response,
        )

    @tool(
        "find_semantic_evidence",
        (
            "Search all datasource columns for question concepts or literal "
            "values not available in the compact repair packet."
        ),
        {"search_terms": list, "candidate_tables": list},
    )
    async def find_semantic_evidence(args: Dict[str, Any]) -> Dict[str, Any]:
        response = context.find_semantic_evidence(
            list(args.get("search_terms") or []),
            list(args.get("candidate_tables") or []),
        )
        return context.core.record_tool_call(
            "find_semantic_evidence",
            args,
            response,
        )

    @tool(
        "build_semantic_repair_plan",
        (
            "Build a question-aware repair plan with output binding, "
            "predicate binding, aggregation intent, supported joins, and "
            "validated candidate SQL."
        ),
        {},
    )
    async def build_semantic_repair_plan(
        args: Dict[str, Any],
    ) -> Dict[str, Any]:
        response = context.build_semantic_repair_plan()
        return context.core.record_tool_call(
            "build_semantic_repair_plan",
            args,
            response,
        )

    @tool(
        "verify_join_path",
        "Measure value overlap, join cardinality, fan-out, and null rates for one candidate join.",
        {
            "left_table": str,
            "left_column": str,
            "right_table": str,
            "right_column": str,
        },
    )
    async def verify_join_path(args: Dict[str, Any]) -> Dict[str, Any]:
        response = context.verify_join_path(
            str(args.get("left_table") or ""),
            str(args.get("left_column") or ""),
            str(args.get("right_table") or ""),
            str(args.get("right_column") or ""),
        )
        return context.core.record_tool_call(
            "verify_join_path",
            args,
            response,
        )

    @tool(
        "repair_join_path",
        (
            "Inspect every join in the rejected SQL, measure support, and "
            "build candidates using value-backed raw or normalized keys."
        ),
        {},
    )
    async def repair_join_path(args: Dict[str, Any]) -> Dict[str, Any]:
        response = context.repair_join_path()
        return context.core.record_tool_call(
            "repair_join_path",
            args,
            response,
        )

    @tool(
        "repair_type_mismatch",
        (
            "Inspect join operand types and build safe cast or normalized-key "
            "candidate repairs when values prove compatibility."
        ),
        {},
    )
    async def repair_type_mismatch(
        args: Dict[str, Any],
    ) -> Dict[str, Any]:
        response = context.repair_type_mismatch()
        return context.core.record_tool_call(
            "repair_type_mismatch",
            args,
            response,
        )

    @tool(
        "explain_empty_result",
        "Locate the join or predicate stage that turns a query result into zero rows.",
        {"sql": str},
    )
    async def explain_empty_result(args: Dict[str, Any]) -> Dict[str, Any]:
        response = context.explain_empty_result(
            str(args.get("sql") or ""),
        )
        return context.core.record_tool_call(
            "explain_empty_result",
            args,
            response,
        )

    @tool(
        "submit_candidate",
        (
            "Execute one tool-generated candidate by ID without rewriting "
            "its SQL. Prefer the recommended candidate returned by the "
            "diagnostic tool."
        ),
        {
            "candidate_id": str,
            "failure_hypothesis": str,
            "changed_assumption": str,
        },
    )
    async def submit_candidate(args: Dict[str, Any]) -> Dict[str, Any]:
        response = context.submit_candidate(
            str(args.get("candidate_id") or ""),
            str(args.get("failure_hypothesis") or ""),
            args.get("changed_assumption")
            or args.get("changed_assumptions")
            or "",
        )
        return context.core.record_tool_call(
            "submit_candidate",
            args,
            response,
        )

    @tool(
        "submit_repair",
        (
            "Validate and execute a changed repair hypothesis in one call. "
            "Equivalent SQL and submissions without changed assumptions are rejected."
        ),
        {
            "sql": str,
            "failure_hypothesis": str,
            "changed_assumption": str,
        },
    )
    async def submit_repair(args: Dict[str, Any]) -> Dict[str, Any]:
        response = context.submit_repair(
            str(args.get("sql") or ""),
            str(args.get("failure_hypothesis") or ""),
            args.get("changed_assumption")
            or args.get("changed_assumptions")
            or "",
        )
        return context.core.record_tool_call(
            "submit_repair",
            args,
            response,
        )

    tools_by_name = {
        "accept_observed_result": accept_observed_result,
        "inspect_repair_evidence": inspect_repair_evidence,
        "accept_empty_result": accept_empty_result,
        "repair_bindings": repair_bindings,
        "find_semantic_evidence": find_semantic_evidence,
        "build_semantic_repair_plan": build_semantic_repair_plan,
        "verify_join_path": verify_join_path,
        "repair_join_path": repair_join_path,
        "repair_type_mismatch": repair_type_mismatch,
        "explain_empty_result": explain_empty_result,
        "submit_candidate": submit_candidate,
        "submit_repair": submit_repair,
    }
    return create_sdk_mcp_server(
        name="repair_sql",
        version="1.0.0",
        tools=[
            tools_by_name[name]
            for name in context.allowed_tools
            if name in tools_by_name
        ],
    )
