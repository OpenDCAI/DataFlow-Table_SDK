from __future__ import annotations

from collections.abc import Iterable

from tableflows.contracts import AcceptanceReport, RepairHint, ValidationIssue, ValidationReport, WorkflowState


class RuntimeAcceptanceController:
    """Accepts or rejects runtime outputs using only public runtime evidence."""

    def __init__(
        self,
        max_repair_rounds: int = 0,
        *,
        use_quorum_policy: bool = False,
        max_missing_evidence_for_quorum: int = 8,
        strict_safe_policy: bool = False,
    ) -> None:
        self.max_repair_rounds = max_repair_rounds
        self.use_quorum_policy = use_quorum_policy
        self.max_missing_evidence_for_quorum = max_missing_evidence_for_quorum
        self.strict_safe_policy = strict_safe_policy

    def _semantic_supports(self, reports: list[ValidationReport]) -> list[dict[str, object]]:
        supports: list[dict[str, object]] = []
        semantic_validators = {
            "semantic_aggregation",
            "semantic_fallback",
            "semantic_join_contract",
            "semantic_numeric_definition",
            "semantic_sort",
        }
        for report in reports:
            evidence = report.evidence or {}
            if report.status != "pass":
                continue
            if report.validator_name in semantic_validators:
                compiled = bool(evidence.get("compiled")) or int(evidence.get("compiled_count") or 0) > 0
                if compiled:
                    supports.append({"validator": report.validator_name, "evidence": evidence})
            for family in evidence.get("provenance_support_families") or []:
                if not evidence.get("validated_provenance_support"):
                    continue
                supports.append({"validator": report.validator_name, "provenance_family": family})
        return supports

    def decide(
        self,
        reports: Iterable[ValidationReport],
        *,
        repair_attempts: int = 0,
    ) -> AcceptanceReport:
        report_list = list(reports)
        for report in report_list:
            if report.provider_mode == "oracle":
                raise ValueError("oracle benchmark reports are not allowed in runtime acceptance")

        hard_blocking: list[ValidationIssue] = []
        missing_evidence: list[ValidationIssue] = []
        noncritical_unknown: list[ValidationIssue] = []
        warnings: list[ValidationIssue] = []
        hints: list[RepairHint] = []
        confidences: list[float] = []
        failed_validators: list[str] = []
        unknown_validators: list[str] = []
        for report in report_list:
            confidences.append(report.confidence)
            warnings.extend(report.warnings)
            hints.extend(report.repair_hints)
            if report.status == "unknown":
                unknown_validators.append(report.validator_name)
            if report.status != "pass":
                failed_validators.append(report.validator_name)
                for issue in report.blocking_issues:
                    if issue.issue_type == "blocking_fail":
                        hard_blocking.append(issue)
                    elif issue.issue_type == "missing_evidence":
                        missing_evidence.append(issue)
                    elif issue.issue_type == "noncritical_unknown":
                        noncritical_unknown.append(issue)
                    elif issue.issue_type == "warning":
                        warnings.append(issue)
                    if issue.repair_hint is not None and issue.issue_type == "blocking_fail":
                        hints.append(issue.repair_hint)

        semantic_supports = self._semantic_supports(report_list)
        if not hard_blocking and not self.use_quorum_policy:
            return AcceptanceReport(
                accepted=True,
                decision="accept",
                confidence=min(confidences) if confidences else 0.5,
                nonblocking_warnings=warnings,
                evidence={"validator_count": len(report_list), "policy": "legacy_all_nonblocking"},
            )

        if not hard_blocking and self.use_quorum_policy:
            too_much_missing_evidence = len(missing_evidence) > self.max_missing_evidence_for_quorum
            if (semantic_supports and not too_much_missing_evidence) or not (missing_evidence or noncritical_unknown):
                return AcceptanceReport(
                    accepted=True,
                    decision="accept",
                    confidence=min(confidences) if confidences else 0.5,
                    nonblocking_warnings=warnings + missing_evidence + noncritical_unknown,
                    evidence={
                        "validator_count": len(report_list),
                        "policy": "acceptance_quorum",
                        "acceptance_quorum_passed": True,
                        "semantic_supports": semantic_supports,
                        "unknown_validators": unknown_validators,
                        "max_missing_evidence_for_quorum": self.max_missing_evidence_for_quorum,
                    },
                    metrics={
                        "missing_evidence_count": len(missing_evidence),
                        "noncritical_unknown_count": len(noncritical_unknown),
                        "semantic_support_count": len(semantic_supports),
                    },
                )
            return AcceptanceReport(
                accepted=False,
                decision="human_review",
                confidence=0.25,
                blocking_issues=[],
                nonblocking_warnings=warnings + missing_evidence + noncritical_unknown,
                evidence={
                    "failed_validators": failed_validators,
                    "unknown_validators": unknown_validators,
                    "policy": "acceptance_quorum",
                    "acceptance_quorum_passed": False,
                    "reason": "too_much_missing_evidence" if too_much_missing_evidence else "missing_semantic_or_provenance_support",
                    "max_missing_evidence_for_quorum": self.max_missing_evidence_for_quorum,
                },
                metrics={
                    "missing_evidence_count": len(missing_evidence),
                    "noncritical_unknown_count": len(noncritical_unknown),
                    "semantic_support_count": 0,
                },
            )

        can_repair = bool(hints) and repair_attempts < self.max_repair_rounds
        return AcceptanceReport(
            accepted=False,
            decision="repair" if can_repair else "fail",
            confidence=0.0,
            blocking_issues=hard_blocking,
            nonblocking_warnings=warnings + missing_evidence + noncritical_unknown,
            repair_hints=hints,
            evidence={
                "failed_validators": failed_validators,
                "unknown_validators": unknown_validators,
                "repair_attempts": repair_attempts,
                "max_repair_rounds": self.max_repair_rounds,
                "policy": "acceptance_quorum" if self.use_quorum_policy else "legacy_all_nonblocking",
                "acceptance_quorum_passed": False,
            },
            metrics={
                "blocking_fail_count": len(hard_blocking),
                "missing_evidence_count": len(missing_evidence),
                "noncritical_unknown_count": len(noncritical_unknown),
                "semantic_support_count": len(semantic_supports),
            },
        )

    def decide_state(self, state: WorkflowState, *, repair_attempts: int = 0) -> AcceptanceReport:
        state.assert_no_oracle_runtime_feedback()
        report = self.decide(state.validation_reports, repair_attempts=repair_attempts)
        if self.strict_safe_policy and report.accepted:
            strict_report = self._apply_strict_safe_policy(state, report)
            if strict_report is not None:
                report = strict_report
        state.acceptance_report = report
        return report

    def _semantic_task_families(self, state: WorkflowState) -> set[str]:
        task = state.task_contract
        text = (task.task_text or "").lower()
        families: set[str] = set()
        if task.join_contracts or task.joins or any(token in text for token in ["join", "merge", "match", "mapping relationship", "corresponding"]):
            families.add("join")
        if task.aggregation_contracts or task.aggregation_functions or any(token in text for token in ["group", "aggregate", "sum", "average", "mean", "count", "pivot"]):
            families.add("aggregation")
        if task.numeric_definition_contracts or task.numeric_rules or task.normalization_rules or any(token in text for token in ["normalize", "z-score", "standardization", "min-max", "ratio"]):
            families.add("numeric")
        if task.sort_contracts or task.sort_rules or any(token in text for token in ["sort", "top", "rank", "ascending", "descending"]):
            families.add("sort")
        if task.fallback_contracts or task.null_fallback_rules or any(token in text for token in ["missing", "null", "unknown", "fallback", "fill"]):
            families.add("fallback")
        return families

    def _unknown_relevant_validators(self, reports: list[ValidationReport], families: set[str]) -> list[str]:
        relevant = {
            "join": {"join_key_coverage", "join_cardinality", "duplicate_key_policy", "semantic_join_contract"},
            "aggregation": {"aggregation_contract", "semantic_aggregation"},
            "numeric": {"numeric_definition", "numeric_rules", "rounding", "semantic_numeric_definition"},
            "sort": {"sort_order", "topk_sort", "semantic_sort"},
            "fallback": {"fallback_semantics", "null_sanity", "semantic_fallback"},
        }
        names = set().union(*(relevant.get(family, set()) for family in families))
        return sorted(report.validator_name for report in reports if report.status == "unknown" and report.validator_name in names)

    def _critical_contract_ambiguities(self, state: WorkflowState, families: set[str]) -> list[str]:
        task = state.task_contract
        issues: list[str] = []
        if task.contract_ambiguous:
            issues.append("task_contract_ambiguous")
        if "join" in families and any(contract.contract_ambiguous for contract in task.join_contracts):
            issues.append("join_contract_ambiguous")
        if "aggregation" in families and any(contract.contract_ambiguous or contract.contract_incomplete for contract in task.aggregation_contracts):
            issues.append("aggregation_contract_ambiguous")
        if "numeric" in families and any(contract.contract_ambiguous or contract.contract_incomplete for contract in task.numeric_definition_contracts):
            issues.append("numeric_contract_ambiguous")
        if "fallback" in families and any(contract.contract_ambiguous or contract.contract_incomplete for contract in task.fallback_contracts):
            issues.append("fallback_contract_ambiguous")
        return issues

    def _apply_strict_safe_policy(self, state: WorkflowState, report: AcceptanceReport) -> AcceptanceReport | None:
        reports = list(state.validation_reports)
        families = self._semantic_task_families(state)
        semantic_supports = self._semantic_supports(reports)
        critical_ambiguities = self._critical_contract_ambiguities(state, families)
        unknown_relevant = self._unknown_relevant_validators(reports, families)
        synthesized_provenance_only = False
        for validation in reports:
            if validation.validator_name == "semantic_provenance" and validation.evidence.get("provenance_synthesized"):
                synthesized_provenance_only = True

        reasons: list[str] = []
        if families and not semantic_supports:
            reasons.append("missing_independent_semantic_public_check")
        if critical_ambiguities:
            reasons.append("critical_contract_ambiguity")
        if unknown_relevant:
            reasons.append("relevant_validator_unknown")
        if synthesized_provenance_only and families and not semantic_supports:
            reasons.append("provenance_alone_is_not_semantic_support")

        if not reasons:
            report.evidence["strict_safe_policy"] = {
                "passed": True,
                "semantic_task_families": sorted(families),
                "semantic_supports": semantic_supports,
            }
            return None

        return AcceptanceReport(
            accepted=False,
            decision="human_review",
            confidence=min(report.confidence, 0.2),
            blocking_issues=[],
            nonblocking_warnings=report.nonblocking_warnings,
            evidence={
                **report.evidence,
                "policy": "strict_safe_acceptance",
                "strict_safe_policy": {
                    "passed": False,
                    "reasons": reasons,
                    "semantic_task_families": sorted(families),
                    "semantic_supports": semantic_supports,
                    "critical_contract_ambiguities": critical_ambiguities,
                    "unknown_relevant_validators": unknown_relevant,
                    "provenance_alone_disallowed": synthesized_provenance_only,
                },
            },
            metrics={
                **report.metrics,
                "strict_safe_blocked": 1,
                "semantic_support_count": len(semantic_supports),
                "unknown_relevant_validator_count": len(unknown_relevant),
            },
        )
