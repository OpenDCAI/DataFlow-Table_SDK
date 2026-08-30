"""Bounded execute-observe support for the active Processing model session."""

from __future__ import annotations

import ast
import hashlib
import json
import re
import shutil
from copy import copy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pandas as pd
from openpyxl import load_workbook
from openpyxl.formula import Tokenizer
from openpyxl.formula.translate import Translator
from openpyxl.utils.cell import get_column_letter, range_boundaries

from ..sandbox.python_runner import run_solution_script


_SIMPLE_CELL_REFERENCE_RE = re.compile(
    r"^(?:(?:'(?P<quoted>(?:[^']|'')+)'|(?P<plain>[^'!]+))!)?"
    r"\$?(?P<column>[A-Z]{1,3})\$?(?P<row>[1-9][0-9]*)$",
    re.IGNORECASE,
)
_BARE_A1_RANGE_RE = re.compile(
    r"(?<![A-Za-z0-9_!])(?P<range>\$?[A-Z]{1,3}\$?[1-9][0-9]*"
    r"(?::\$?[A-Z]{1,3}\$?[1-9][0-9]*)?)(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
_FORMULA_ERROR_MARKERS = ("#REF!", "#VALUE!", "#NAME?", "#DIV/0!")


@dataclass
class CandidateProbeSession:
    workspace_root: Path
    probe_root: Path
    max_executions: int = 2
    timeout_sec: int = 180
    public_task: str = ""
    executions: list[dict[str, Any]] = field(default_factory=list)
    inspection_records: list[dict[str, Any]] = field(default_factory=list)
    require_grounded_scope_confirmation: bool = False
    declared_preserve_ranges: list[dict[str, str]] = field(default_factory=list)
    declared_write_targets: list[dict[str, Any]] = field(default_factory=list)
    declared_write_contract_complete: bool = False
    declared_write_contract_issues: list[str] = field(default_factory=list)
    declared_formula_error_targets: list[dict[str, Any]] = field(default_factory=list)
    declared_formula_error_target_issues: list[str] = field(default_factory=list)
    harness_write_hints: list[dict[str, Any]] = field(default_factory=list)
    harness_hint_decisions: list[dict[str, Any]] = field(default_factory=list)
    harness_hint_decision_issues: list[str] = field(default_factory=list)
    formula_frontiers: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.formula_frontiers = _ground_formula_frontiers(self.workspace_root)

    def configure_harness_write_hints(self, hints: Any) -> None:
        """Ground r5.2 profile locators as advisory scope evidence.

        Hints are neither task semantics nor mandatory writes.  They participate
        in the combined write envelope and must be acknowledged by the model so
        a useful locator cannot be silently ignored.
        """

        self.harness_write_hints = _ground_harness_write_hints(
            self.workspace_root,
            hints,
        )
        for observation in self.executions:
            self._apply_declared_write_contract(observation)
            self._apply_scope_reconciliation(observation)

    def record_sheet_inspection(
        self,
        *,
        workbook: str,
        sheet: str,
        returned_range: str,
    ) -> None:
        """Record exact workbook coverage returned to the active model session.

        This ledger records only tool provenance. It does not infer whether the
        inspected range is the business target. Scope-risk confirmation can
        later cite this coverage instead of proving itself with a rewritten
        declaration.
        """

        record = _ground_inspection_record(
            self.workspace_root,
            workbook=workbook,
            sheet=sheet,
            coordinate=returned_range,
        )
        if record is None:
            return
        key = (
            str(record.get("workbook") or "").casefold(),
            str(record.get("sheet") or "").casefold(),
            str(record.get("range") or "").casefold(),
        )
        if any(
            (
                str(item.get("workbook") or "").casefold(),
                str(item.get("sheet") or "").casefold(),
                str(item.get("range") or "").casefold(),
            )
            == key
            for item in self.inspection_records
        ):
            return
        self.inspection_records.append(record)

    def configure_task_contract(self, task_contract: dict[str, Any] | None) -> None:
        """Ground exact model-declared preserve ranges and expected write effects.

        Natural-language preserve claims remain advisory. A bare A1 range is
        accepted only for a single-sheet input workbook, so the runtime never
        guesses which worksheet a model meant. Typed write targets use their
        explicit sheet and range; they describe the model's intended effect,
        not task semantics or write permission.
        """

        self.declared_preserve_ranges = _ground_declared_preserve_ranges(
            self.workspace_root,
            task_contract,
        )
        self._configure_declared_write_contract(task_contract)
        self._configure_formula_error_targets(task_contract)
        self._configure_harness_hint_decisions(task_contract)
        for observation in self.executions:
            self._apply_declared_preserve_contract(observation)
            self._apply_declared_write_contract(observation)
            self._apply_scope_reconciliation(observation)
            self._apply_formula_error_contract(observation)

    def configure_write_targets(self, write_targets: Any) -> None:
        """Configure candidate-local expected effects without erasing preserves."""

        self._configure_declared_write_contract(
            {"write_targets": write_targets}
            if isinstance(write_targets, list)
            else None
        )
        for observation in self.executions:
            self._apply_declared_write_contract(observation)
            self._apply_scope_reconciliation(observation)

    def configure_search_hint_decisions(self, decisions: Any) -> None:
        """Configure model dispositions for advisory r5.2 search regions."""

        self._configure_harness_hint_decisions(
            {"search_hint_decisions": decisions}
            if isinstance(decisions, list)
            else None
        )
        for observation in self.executions:
            self._apply_scope_reconciliation(observation)

    def configure_formula_error_targets(self, targets: Any) -> None:
        """Configure model-owned obligations for source formula-error cells."""

        self._configure_formula_error_targets(
            {"formula_error_targets": targets}
            if isinstance(targets, list)
            else None
        )
        for observation in self.executions:
            self._apply_formula_error_contract(observation)

    def _configure_declared_write_contract(
        self,
        task_contract: dict[str, Any] | None,
    ) -> None:
        (
            grounded_writes,
            writes_complete,
            write_issues,
        ) = _ground_declared_write_targets(self.workspace_root, task_contract)
        explicitly_supplied = bool(
            isinstance(task_contract, dict)
            and isinstance(task_contract.get("write_targets"), list)
        )
        if explicitly_supplied or not (self.executions and self.declared_write_targets):
            self.declared_write_targets = grounded_writes
            self.declared_write_contract_complete = writes_complete
            self.declared_write_contract_issues = write_issues
        # A later payload may omit task_contract entirely (for example a
        # script-only final response). Omission keeps the session's last exact
        # declaration and its validity; an explicit [] remains the way to
        # clear it. Retention is state, not a grounding error.

    def _configure_harness_hint_decisions(
        self,
        task_contract: dict[str, Any] | None,
    ) -> None:
        decisions, issues = _ground_harness_hint_decisions(
            self.workspace_root,
            task_contract,
        )
        explicitly_supplied = bool(
            isinstance(task_contract, dict)
            and isinstance(task_contract.get("search_hint_decisions"), list)
        )
        if explicitly_supplied or not (self.executions and self.harness_hint_decisions):
            self.harness_hint_decisions = decisions
            self.harness_hint_decision_issues = issues
        # As with write targets, omission retains prior decisions while an
        # explicit [] clears them. A script-only final response must not turn
        # already-grounded decisions into a synthetic validation error.

    def _configure_formula_error_targets(
        self,
        task_contract: dict[str, Any] | None,
    ) -> None:
        targets, issues = _ground_formula_error_targets(
            self.workspace_root,
            task_contract,
        )
        explicitly_supplied = bool(
            isinstance(task_contract, dict)
            and "formula_error_targets" in task_contract
        )
        if explicitly_supplied or not self.executions:
            self.declared_formula_error_targets = targets
            self.declared_formula_error_target_issues = issues

    @property
    def remaining_executions(self) -> int:
        return max(0, int(self.max_executions) - len(self.executions))

    def execute(
        self,
        script: str,
        *,
        base_candidate_id: str | None = None,
        revision_reason: str = "",
        confirm_preservation: bool = False,
        confirm_observed_risks: bool = False,
        confirmation_evidence: Any = None,
    ) -> dict[str, Any]:
        """Execute a versioned candidate and return bounded factual observations.

        The first candidate starts the task-local lineage.  A later candidate
        must explicitly identify the immediately preceding candidate and state
        why execution evidence warrants a revision.  This keeps the model-led
        loop adaptive without letting retries silently become unrelated
        best-of-N samples.
        """

        text = str(script or "")
        if confirm_preservation or confirm_observed_risks:
            return self._confirm_preservation(
                text,
                base_candidate_id=base_candidate_id,
                justification=revision_reason,
                confirmation_evidence=confirmation_evidence,
            )
        if self.remaining_executions <= 0:
            return {
                "accepted": False,
                "reason": "candidate_probe_budget_exhausted",
                "max_executions": max(0, int(self.max_executions)),
                "remaining_executions": 0,
            }
        lineage_error = self._lineage_error(
            text,
            base_candidate_id=base_candidate_id,
            revision_reason=revision_reason,
        )
        if lineage_error is not None:
            return lineage_error
        try:
            tree = ast.parse(text, filename="<processing-candidate-probe>", mode="exec")
        except SyntaxError as exc:
            return {
                "accepted": False,
                "reason": "candidate_script_syntax_error",
                "error": f"{type(exc).__name__}: {exc}",
            }
        if not _has_artifact_writer(tree):
            return {
                "accepted": False,
                "reason": "candidate_probe_requires_artifact_writer",
                "message": (
                    "execute_candidate is for a complete candidate that writes an artifact; "
                    "use inspection tools for read-only diagnostics"
                ),
                "execution_budget_consumed": False,
            }
        required_markers = ("argparse", "--input", "--output_path_dir")
        if not all(marker in text for marker in required_markers):
            return {
                "accepted": False,
                "reason": "candidate_script_protocol_missing",
                "required_markers": list(required_markers),
            }

        latest = self.executions[-1] if self.executions else None
        allowed_revision_cells = (
            _allowed_revision_cells(latest) if base_candidate_id and latest else []
        )
        if latest is not None and allowed_revision_cells:
            static_scope = _static_revision_scope_preflight(
                tree,
                parent=latest,
                workspace_root=self.workspace_root,
                allowed_cells=allowed_revision_cells,
            )
            if static_scope.get("new_writes_outside_allowed_cells"):
                return _non_consuming_rejection(
                    "revision_adds_static_writes_outside_allowed_cells",
                    expected_base_candidate_id=str(latest.get("candidate_id") or ""),
                    allowed_revision_cells=allowed_revision_cells,
                    static_scope=static_scope,
                    remaining_executions=self.remaining_executions,
                )

        probe_index = len(self.executions) + 1
        script_sha256 = hashlib.sha256(text.encode("utf-8")).hexdigest()
        # The digest is an internal integrity ticket.  A session-local ordinal
        # is sufficient for the model-facing lineage protocol.
        candidate_id = f"candidate_{probe_index}"
        session_root = self.probe_root.resolve()
        workspace = self.workspace_root.resolve()
        if workspace == session_root or session_root in workspace.parents:
            raise RuntimeError("candidate probe output must be outside the read-only input workspace")
        # Benchmark and service workspaces can already be deeply nested on
        # Windows. Keep private probe components deliberately short so a
        # correct candidate is not rejected by the legacy MAX_PATH boundary.
        probe_dir = session_root / f"p{probe_index}"
        if probe_dir.exists():
            if probe_dir.is_symlink() or session_root not in probe_dir.resolve().parents:
                raise RuntimeError(f"refusing to reset unsafe candidate probe path: {probe_dir}")
            shutil.rmtree(probe_dir)
        output_dir = probe_dir / "o"
        probe_dir.mkdir(parents=True, exist_ok=False)
        script_path = probe_dir / "c.py"
        script_path.write_text(text, encoding="utf-8")

        result = run_solution_script(
            script_path=script_path,
            input_dir=workspace,
            output_dir=output_dir,
            timeout_sec=max(1, int(self.timeout_sec)),
            sandbox_enabled=True,
        )
        artifact_observations = [
            _observe_artifact(Path(path), output_dir=output_dir)
            for path in result.output_files[:8]
        ]
        _attach_workbook_diffs(
            artifact_observations,
            output_files=[Path(path) for path in result.output_files[:8]],
            workspace_root=workspace,
            write_scope_ranges=self._combined_write_scope_ranges(),
        )
        observation = {
            "accepted": True,
            "candidate_id": candidate_id,
            "base_candidate_id": str(base_candidate_id or ""),
            "revision_reason": _bounded_text(revision_reason, 500),
            "probe_index": probe_index,
            "script_sha256": script_sha256,
            "execution": {
                "ok": result.ok,
                "returncode": result.returncode,
                "stdout_tail": result.stdout[-1500:],
                "stderr_tail": result.stderr[-5000:],
            },
            "artifacts": artifact_observations,
            "artifact_count": len(result.output_files),
            "observation_policy": (
                "facts_only: execution status, bounded artifact readability, shape, diffs, and newly introduced formula errors; pre-existing source errors are reported but never blamed on the candidate"
            ),
            "probe_dir": str(probe_dir),
            "remaining_executions": self.remaining_executions - 1,
        }
        self._apply_formula_frontier_observations(observation)
        self._apply_declared_preserve_contract(observation)
        self._apply_declared_write_contract(observation)
        self._apply_scope_reconciliation(observation)
        self._apply_formula_error_contract(observation)
        if latest is not None and allowed_revision_cells:
            revision_scope = _assess_revision_scope(
                latest,
                current_probe_dir=probe_dir,
                current_artifacts=artifact_observations,
                allowed_cells=allowed_revision_cells,
            )
            observation["revision_scope"] = revision_scope
            observation["revision_scope_conformance"] = revision_scope.get("valid")
        observation["artifact_usable"] = _artifact_usable(observation)
        observation["execution_verified"] = _execution_verified(observation)
        observation["revision_allowed"] = bool(
            observation["remaining_executions"] > 0
            and not observation["execution_verified"]
        )
        observation["factual_blockers"] = _factual_blockers(observation)
        if observation["revision_allowed"]:
            observation["allowed_revision_cells"] = _allowed_revision_cells(observation)
        self.executions.append(observation)
        (probe_dir / "candidate.json").write_text(
            json.dumps(observation, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
        return observation

    def validation_for_script(self, script: str) -> dict[str, Any]:
        """Report whether the exact final script was successfully probed."""

        script_sha256 = hashlib.sha256(str(script or "").encode("utf-8")).hexdigest()
        matching = next(
            (
                item
                for item in reversed(self.executions)
                if item.get("script_sha256") == script_sha256
            ),
            None,
        )
        matching_has_proven_formula_issue = bool(
            matching
            and any(
                (artifact.get("workbook_diff") or {}).get("proven_formula_issues")
                for artifact in matching.get("artifacts") or []
                if isinstance(artifact, dict)
            )
        )
        matching_needs_preservation_confirmation = bool(
            matching and _preservation_confirmation_required(matching)
        )
        matching_needs_scope_review = bool(
            matching and _scope_review_confirmation_required(matching)
        )
        matching_has_formula_error_obligation = bool(
            matching and _formula_error_obligation_blocks(matching)
        )
        return {
            "schema_version": "dataflow.processing.candidate_probe_validation.v3",
            "script_sha256": script_sha256,
            "probe_used": bool(self.executions),
            "matched_candidate_id": str((matching or {}).get("candidate_id") or ""),
            "artifact_usable": bool(matching and _artifact_usable(matching)),
            "execution_verified": bool(matching and _execution_verified(matching)),
            "reason": (
                "exact_final_script_executed_with_readable_artifact"
                if matching and _execution_verified(matching)
                else "exact_final_script_needs_write_scope_reconciliation"
                if matching and _write_scope_reconciliation_blocks(matching)
                else "exact_final_script_contradicts_declared_effect"
                if matching and _declared_effect_mismatch(matching)
                else "exact_final_script_pending_preservation_confirmation"
                if matching_needs_preservation_confirmation
                else "exact_final_script_pending_scope_divergence_review"
                if matching_needs_scope_review
                else "exact_final_script_has_unresolved_declared_formula_error"
                if matching_has_formula_error_obligation
                else "exact_final_script_has_proven_formula_issue"
                if matching_has_proven_formula_issue
                else "exact_final_script_produced_recoverable_artifact_but_execution_failed"
                if matching and _artifact_usable(matching)
                else "matching_probe_failed_or_artifact_unreadable"
                if matching
                else "final_script_not_executed_in_active_session"
            ),
            "remaining_executions": self.remaining_executions,
        }

    def report(self) -> dict[str, Any]:
        """Return a script-free audit view for the run transcript."""

        return {
            "schema_version": "dataflow.processing.candidate_probe_session.v5",
            "max_executions": max(0, int(self.max_executions)),
            "execution_count": len(self.executions),
            "remaining_executions": self.remaining_executions,
            "selection_policy": (
                "objective_facts_only: a successful readable candidate whose observed diff "
                "stays inside the combined model-plus-profile write envelope and does not "
                "contradict its typed edit shape is terminal; profile hints are review "
                "obligations, never mandatory writes; "
                "a failed repair replaces its parent only after clearing the factual blocker"
            ),
            "selected_candidate_id": (
                (self.best_available_candidate() or ("", "", ""))[0]
            ),
            "inspection_records": [
                _public_range_record(item) for item in self.inspection_records
            ],
            "candidates": [
                {
                    "candidate_id": item.get("candidate_id"),
                    "base_candidate_id": item.get("base_candidate_id"),
                    "revision_reason": item.get("revision_reason"),
                    "script_sha256": item.get("script_sha256"),
                    "artifact_usable": item.get("artifact_usable"),
                    "execution_verified": item.get("execution_verified"),
                    "factual_blockers": list(item.get("factual_blockers") or []),
                    "allowed_revision_cells": list(
                        item.get("allowed_revision_cells") or []
                    ),
                    "revision_scope_conformance": item.get(
                        "revision_scope_conformance"
                    ),
                    "preservation_confirmation": item.get(
                        "preservation_confirmation"
                    ),
                    "declared_preserve_violations": list(
                        item.get("declared_preserve_violations") or []
                    ),
                    "declared_effect_observation": dict(
                        item.get("declared_effect_observation") or {}
                    ),
                    "write_scope_reconciliation": dict(
                        item.get("write_scope_reconciliation") or {}
                    ),
                    "formula_error_obligations": dict(
                        item.get("formula_error_obligations") or {}
                    ),
                    "unresolved_formula_frontiers": list(
                        item.get("unresolved_formula_frontiers") or []
                    ),
                    "artifact_count": item.get("artifact_count"),
                }
                for item in self.executions
            ],
            "declared_preserve_ranges": list(self.declared_preserve_ranges),
            "declared_write_targets": list(self.declared_write_targets),
            "declared_write_contract_complete": self.declared_write_contract_complete,
            "declared_write_contract_issues": list(
                self.declared_write_contract_issues
            ),
            "declared_formula_error_targets": [
                _public_range_record(item)
                for item in self.declared_formula_error_targets
            ],
            "declared_formula_error_target_issues": list(
                self.declared_formula_error_target_issues
            ),
            "harness_write_hints": [
                _public_range_record(item) for item in self.harness_write_hints
            ],
            "harness_hint_decisions": [
                _public_range_record(item) for item in self.harness_hint_decisions
            ],
            "harness_hint_decision_issues": list(
                self.harness_hint_decision_issues
            ),
            "formula_frontiers": list(self.formula_frontiers),
        }

    def best_available_candidate(self) -> tuple[str, str, str] | None:
        """Return the strongest candidate supported by objective runtime facts.

        Candidate scripts remain private probe artifacts and are deliberately
        omitted from ``report``.  A fully verified candidate outranks a
        recoverable artifact from a non-zero process.  Ties retain the earlier
        candidate, so an attempted repair cannot replace its parent without
        clearing the blocker that justified the repair.
        """

        probe_root = self.probe_root.resolve()
        ranked = sorted(
            (
                item
                for item in self.executions
                if _artifact_usable(item)
            ),
            key=lambda item: (
                0 if _execution_verified(item) else 1,
                int(item.get("probe_index") or 0),
            ),
        )
        for item in ranked:
            probe_dir = Path(str(item.get("probe_dir") or "")).resolve()
            if probe_root not in probe_dir.parents:
                continue
            script_path = (probe_dir / "c.py").resolve()
            if probe_dir not in script_path.parents or not script_path.is_file():
                continue
            try:
                script = script_path.read_text(encoding="utf-8")
            except OSError:
                continue
            script_sha256 = hashlib.sha256(script.encode("utf-8")).hexdigest()
            if script_sha256 != item.get("script_sha256"):
                continue
            reason = (
                "first_fully_verified_candidate"
                if _execution_verified(item)
                else "earliest_recoverable_artifact_after_unresolved_execution_failure"
            )
            return str(item.get("candidate_id") or ""), script, reason
        return None

    def _lineage_error(
        self,
        script: str,
        *,
        base_candidate_id: str | None,
        revision_reason: str,
    ) -> dict[str, Any] | None:
        if not self.executions:
            if base_candidate_id:
                return _non_consuming_rejection(
                    "first_candidate_cannot_have_base",
                    remaining_executions=self.remaining_executions,
                )
            return None
        latest = self.executions[-1]
        latest_id = str(latest.get("candidate_id") or "")
        if not base_candidate_id:
            return _non_consuming_rejection(
                "revision_requires_base_candidate_id",
                expected_base_candidate_id=latest_id,
                remaining_executions=self.remaining_executions,
            )
        if str(base_candidate_id) != latest_id:
            return _non_consuming_rejection(
                "revision_base_must_be_latest_candidate",
                expected_base_candidate_id=latest_id,
                remaining_executions=self.remaining_executions,
            )
        if not str(revision_reason or "").strip():
            return _non_consuming_rejection(
                "revision_requires_evidence_reason",
                expected_base_candidate_id=latest_id,
                remaining_executions=self.remaining_executions,
            )
        script_sha256 = hashlib.sha256(str(script or "").encode("utf-8")).hexdigest()
        if script_sha256 == latest.get("script_sha256"):
            return _non_consuming_rejection(
                "revision_script_is_unchanged",
                expected_base_candidate_id=latest_id,
                remaining_executions=self.remaining_executions,
            )
        if _execution_verified(latest):
            return _non_consuming_rejection(
                "verified_candidate_is_terminal",
                expected_base_candidate_id=latest_id,
                remaining_executions=self.remaining_executions,
                message=(
                    "Return the current candidate unchanged. No new objective failure was observed, "
                    "so another semantic variant is not authorized."
                ),
            )
        return None

    def _confirm_preservation(
        self,
        script: str,
        *,
        base_candidate_id: str | None,
        justification: str,
        confirmation_evidence: Any = None,
    ) -> dict[str, Any]:
        """Let the model explicitly accept a narrow destructive-change risk.

        The runtime identifies only observable high-impact transitions. It
        does not decide their business meaning. Confirmation therefore keeps
        semantic authority with the model, consumes no execution slot, and is
        valid only for the exact already executed script.
        """

        if not self.executions:
            return _non_consuming_rejection(
                "preservation_confirmation_requires_candidate",
                remaining_executions=self.remaining_executions,
            )
        latest = self.executions[-1]
        latest_id = str(latest.get("candidate_id") or "")
        if str(base_candidate_id or "") != latest_id:
            return _non_consuming_rejection(
                "preservation_confirmation_requires_latest_candidate",
                expected_base_candidate_id=latest_id,
                remaining_executions=self.remaining_executions,
            )
        script_sha256 = hashlib.sha256(script.encode("utf-8")).hexdigest()
        if script_sha256 != latest.get("script_sha256"):
            return _non_consuming_rejection(
                "preservation_confirmation_script_must_be_unchanged",
                expected_base_candidate_id=latest_id,
                remaining_executions=self.remaining_executions,
            )
        risks = _preservation_risks(latest)
        scope_risks = _scope_review_risks(latest)
        frontiers = list(latest.get("unresolved_formula_frontiers") or [])
        grounded_scope_evidence = {
            "valid": False,
            "evidence": [],
            "required_risk_cells": [],
            "issues": [],
        }
        if scope_risks and self.require_grounded_scope_confirmation:
            grounded_scope_evidence = _ground_scope_confirmation_evidence(
                public_task=self.public_task,
                inspection_records=self.inspection_records,
                scope_risks=scope_risks,
                raw_evidence=confirmation_evidence,
            )
        if (
            scope_risks
            and self.require_grounded_scope_confirmation
            and not grounded_scope_evidence["valid"]
        ):
            return _non_consuming_rejection(
                "scope_confirmation_requires_grounded_evidence",
                expected_base_candidate_id=latest_id,
                required_risk_cells=grounded_scope_evidence["required_risk_cells"],
                evidence_issues=grounded_scope_evidence["issues"],
                available_inspection_ranges=[
                    _public_range_record(item) for item in self.inspection_records
                ],
                remaining_executions=self.remaining_executions,
            )
        reason = str(justification or "").strip()
        evidence_source = "revision_reason"
        if len(reason) < 20 and not scope_risks:
            reason = _declared_write_confirmation_evidence(
                latest,
                self.declared_write_targets,
            )
            evidence_source = "typed_write_target_reasons"
        if len(reason) < 20:
            return _non_consuming_rejection(
                "preservation_confirmation_requires_specific_public_evidence",
                expected_base_candidate_id=latest_id,
                remaining_executions=self.remaining_executions,
            )
        if not (
            _preservation_confirmation_required(latest)
            or _formula_frontier_confirmation_required(latest)
            or _scope_review_confirmation_required(latest)
        ):
            return _non_consuming_rejection(
                "candidate_has_no_pending_preservation_risk",
                expected_base_candidate_id=latest_id,
                remaining_executions=self.remaining_executions,
            )
        if scope_risks and self.require_grounded_scope_confirmation:
            evidence_source = "grounded_scope_confirmation_evidence"
        latest["preservation_confirmation"] = {
            "accepted": True,
            "candidate_id": latest_id,
            "script_sha256": script_sha256,
            "justification": _bounded_text(reason, 1000),
            "evidence_source": evidence_source,
            "confirmation_evidence": grounded_scope_evidence["evidence"],
            "risk_cells": sorted(
                {
                    str(item.get("cell") or "")
                    for item in [*risks, *scope_risks]
                    if str(item.get("cell") or "")
                }
                | {
                    str(item.get("cell") or "")
                    for item in frontiers
                    if str(item.get("cell") or "")
                },
                key=str.casefold,
            ),
            "authority": "same_model_explicit_confirmation",
            "observed_risk_types": [
                *(("destructive_value_transition",) if risks else ()),
                *(("model_harness_scope_divergence",) if scope_risks else ()),
                *(("unresolved_formula_frontier",) if frontiers else ()),
            ],
        }
        latest["execution_verified"] = _execution_verified(latest)
        latest["factual_blockers"] = _factual_blockers(latest)
        latest["revision_allowed"] = bool(
            self.remaining_executions > 0 and not latest["execution_verified"]
        )
        latest["allowed_revision_cells"] = (
            _allowed_revision_cells(latest) if latest["revision_allowed"] else []
        )
        probe_dir = Path(str(latest.get("probe_dir") or ""))
        if probe_dir.is_dir():
            (probe_dir / "candidate.json").write_text(
                json.dumps(latest, ensure_ascii=False, indent=2, default=str),
                encoding="utf-8",
            )
        return {
            **latest,
            "confirmation_only": True,
            "execution_budget_consumed": False,
        }

    def _apply_formula_frontier_observations(
        self,
        observation: dict[str, Any],
    ) -> None:
        if not self.formula_frontiers:
            observation["unresolved_formula_frontiers"] = []
            return
        probe_dir = Path(str(observation.get("probe_dir") or ""))
        unresolved: list[dict[str, Any]] = []
        for artifact in observation.get("artifacts") or []:
            if not isinstance(artifact, dict) or artifact.get("kind") != "workbook":
                continue
            output_path = probe_dir / "o" / str(artifact.get("name") or "")
            if not output_path.is_file():
                continue
            workbook = load_workbook(output_path, read_only=True, data_only=False, keep_links=False)
            try:
                for item in self.formula_frontiers:
                    sheet_name = str(item.get("sheet") or "")
                    coordinate = str(item.get("coordinate") or "")
                    if sheet_name not in workbook.sheetnames or not coordinate:
                        continue
                    if workbook[sheet_name][coordinate].value is None:
                        unresolved.append(dict(item))
            finally:
                workbook.close()
        observation["unresolved_formula_frontiers"] = unresolved[:80]

    def _apply_declared_preserve_contract(
        self,
        observation: dict[str, Any],
    ) -> None:
        if not self.declared_preserve_ranges:
            observation["declared_preserve_violations"] = []
            return
        probe_dir = Path(str(observation.get("probe_dir") or ""))
        violations: list[dict[str, Any]] = []
        for artifact in observation.get("artifacts") or []:
            if not isinstance(artifact, dict) or artifact.get("kind") != "workbook":
                continue
            output_path = probe_dir / "o" / str(artifact.get("name") or "")
            if not output_path.is_file():
                continue
            source_workbooks = sorted(
                path
                for path in self.workspace_root.iterdir()
                if path.is_file()
                and path.suffix.casefold() in {".xlsx", ".xlsm", ".xltx", ".xltm"}
            )
            source_path = _select_source_workbook(source_workbooks, output_path)
            if source_path is None:
                continue
            violations.extend(
                _declared_preserve_violations(
                    source_path,
                    output_path,
                    self.declared_preserve_ranges,
                )
            )
        observation["declared_preserve_violations"] = violations[:200]
        observation["execution_verified"] = _execution_verified(observation)
        observation["factual_blockers"] = _factual_blockers(observation)
        observation["revision_allowed"] = bool(
            observation.get("remaining_executions", self.remaining_executions) > 0
            and not observation["execution_verified"]
        )
        observation["allowed_revision_cells"] = (
            _allowed_revision_cells(observation)
            if observation["revision_allowed"]
            else []
        )
        if probe_dir.is_dir():
            (probe_dir / "candidate.json").write_text(
                json.dumps(observation, ensure_ascii=False, indent=2, default=str),
                encoding="utf-8",
            )

    def _apply_declared_write_contract(
        self,
        observation: dict[str, Any],
    ) -> None:
        """Compare the model's expected edit shape with the observed diff.

        This is deliberately not a semantic judge.  The model keeps authority
        over which cells should change; the runtime checks only whether the
        executed candidate did what the model said it would do.  Older payloads
        without typed write targets retain the historical behavior.
        """

        observation["declared_effect_observation"] = _observe_declared_effect(
            observation,
            declared_targets=self.declared_write_targets,
            harness_hints=self.harness_write_hints,
            declaration_complete=self.declared_write_contract_complete,
            grounding_issues=self.declared_write_contract_issues,
        )
        observation["execution_verified"] = _execution_verified(observation)
        observation["factual_blockers"] = _factual_blockers(observation)
        observation["revision_allowed"] = bool(
            observation.get("remaining_executions", self.remaining_executions) > 0
            and not observation["execution_verified"]
        )
        observation["allowed_revision_cells"] = (
            _allowed_revision_cells(observation)
            if observation["revision_allowed"]
            else []
        )
        probe_dir = Path(str(observation.get("probe_dir") or ""))
        if probe_dir.is_dir():
            (probe_dir / "candidate.json").write_text(
                json.dumps(observation, ensure_ascii=False, indent=2, default=str),
                encoding="utf-8",
            )

    def _combined_write_scope_ranges(self) -> list[dict[str, Any]]:
        """Return the model/harness union used only as a mutation boundary."""

        return [*self.declared_write_targets, *self.harness_write_hints]

    def _apply_scope_reconciliation(
        self,
        observation: dict[str, Any],
    ) -> None:
        observation["write_scope_reconciliation"] = _reconcile_write_scope(
            observation,
            declared_targets=self.declared_write_targets,
            harness_hints=self.harness_write_hints,
            hint_decisions=self.harness_hint_decisions,
            decision_issues=self.harness_hint_decision_issues,
        )
        observation["execution_verified"] = _execution_verified(observation)
        observation["factual_blockers"] = _factual_blockers(observation)
        observation["revision_allowed"] = bool(
            observation.get("remaining_executions", self.remaining_executions) > 0
            and not observation["execution_verified"]
        )
        observation["allowed_revision_cells"] = (
            _allowed_revision_cells(observation)
            if observation["revision_allowed"]
            else []
        )
        probe_dir = Path(str(observation.get("probe_dir") or ""))
        if probe_dir.is_dir():
            (probe_dir / "candidate.json").write_text(
                json.dumps(observation, ensure_ascii=False, indent=2, default=str),
                encoding="utf-8",
            )

    def _apply_formula_error_contract(
        self,
        observation: dict[str, Any],
    ) -> None:
        observation["formula_error_obligations"] = _observe_formula_error_obligations(
            observation,
            workspace_root=self.workspace_root,
            declared_targets=self.declared_formula_error_targets,
            grounding_issues=self.declared_formula_error_target_issues,
        )
        observation["execution_verified"] = _execution_verified(observation)
        observation["factual_blockers"] = _factual_blockers(observation)
        observation["revision_allowed"] = bool(
            observation.get("remaining_executions", self.remaining_executions) > 0
            and not observation["execution_verified"]
        )
        observation["allowed_revision_cells"] = (
            _allowed_revision_cells(observation)
            if observation["revision_allowed"]
            else []
        )
        probe_dir = Path(str(observation.get("probe_dir") or ""))
        if probe_dir.is_dir():
            (probe_dir / "candidate.json").write_text(
                json.dumps(observation, ensure_ascii=False, indent=2, default=str),
                encoding="utf-8",
            )


def _has_artifact_writer(tree: ast.AST) -> bool:
    writer_methods = {
        "save",
        "to_csv",
        "to_excel",
        "write_text",
        "write_bytes",
        "copy",
        "copy2",
        "copyfile",
        "rename",
        "replace",
    }
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Attribute) and node.func.attr.casefold() in writer_methods:
            return True
        if isinstance(node.func, ast.Name) and node.func.id == "open":
            mode: str | None = None
            if len(node.args) >= 2 and isinstance(node.args[1], ast.Constant):
                mode = str(node.args[1].value)
            for keyword in node.keywords:
                if keyword.arg == "mode" and isinstance(keyword.value, ast.Constant):
                    mode = str(keyword.value.value)
            if mode and any(marker in mode for marker in ("w", "a", "x", "+")):
                return True
    return False


def _non_consuming_rejection(reason: str, **details: Any) -> dict[str, Any]:
    return {
        "accepted": False,
        "reason": reason,
        "execution_budget_consumed": False,
        **details,
    }


def _bounded_text(value: Any, limit: int = 160) -> str:
    text = str(value if value is not None else "")
    return text if len(text) <= limit else text[: max(0, limit - 3)] + "..."


def _blocking_formula_error_cells(artifact: dict[str, Any]) -> list[str]:
    """Return only formula errors introduced by the current candidate.

    A workbook submitted for debugging may already contain broken formulas.
    Those source facts are not evidence that the candidate made the workbook
    worse.  When a source comparison is available, only newly introduced
    error cells are blocking.  If comparison is unavailable, retain the
    conservative historical behavior.
    """

    comparison = artifact.get("formula_error_comparison")
    if isinstance(comparison, dict) and comparison.get("applicable") is True:
        return [str(cell) for cell in artifact.get("new_formula_error_cells") or []]
    return [str(cell) for cell in artifact.get("formula_error_cells") or []]


def _execution_verified(observation: dict[str, Any]) -> bool:
    execution = observation.get("execution") if isinstance(observation, dict) else {}
    artifacts = observation.get("artifacts") if isinstance(observation, dict) else []
    proven_formula_issues = [
        issue
        for artifact in artifacts or []
        if isinstance(artifact, dict)
        for issue in (
            (artifact.get("workbook_diff") or {}).get("proven_formula_issues")
            or []
        )
    ]
    return bool(
        isinstance(execution, dict)
        and execution.get("ok")
        and _artifact_usable(observation)
        and not proven_formula_issues
        and not observation.get("declared_preserve_violations")
        and not _declared_effect_mismatch(observation)
        and not _write_scope_reconciliation_blocks(observation)
        and not _formula_error_obligation_blocks(observation)
        and not _preservation_confirmation_required(observation)
        and not _formula_frontier_confirmation_required(observation)
        and not _scope_review_confirmation_required(observation)
    )


def _artifact_usable(observation: dict[str, Any]) -> bool:
    """Return whether an executed candidate left a safe, readable artifact.

    A model script can save a complete workbook and then fail a self-check.
    That non-zero exit remains a factual blocker, but the artifact is still a
    recoverable incumbent.  Keeping those facts separate lets a later repair
    replace it only after the repair actually clears the blocker.
    """

    artifacts = observation.get("artifacts") if isinstance(observation, dict) else []
    return bool(
        artifacts
        and observation.get("revision_scope_conformance", True) is not False
        and all(
            bool(item.get("readable"))
            and not _blocking_formula_error_cells(item)
            for item in artifacts
            if isinstance(item, dict)
        )
    )


def _factual_blockers(observation: dict[str, Any]) -> list[str]:
    blockers: list[str] = []
    execution = observation.get("execution") or {}
    if not execution.get("ok"):
        blockers.append("candidate_execution_failed")
    if observation.get("revision_scope_conformance") is False:
        blockers.append("revision_changed_cells_outside_declared_targets")
    artifacts = observation.get("artifacts") or []
    if not artifacts:
        blockers.append("candidate_produced_no_artifact")
    for artifact in artifacts:
        if not artifact.get("readable"):
            blockers.append(f"artifact_unreadable:{artifact.get('name') or 'unknown'}")
        if _blocking_formula_error_cells(artifact):
            blockers.append(f"formula_error_cells:{artifact.get('name') or 'unknown'}")
        workbook_diff = artifact.get("workbook_diff") or {}
        for issue in workbook_diff.get("proven_formula_issues") or []:
            blockers.append(
                "proven_formula_issue:"
                f"{issue.get('cell') or 'unknown'}:"
                f"{issue.get('code') or 'unknown'}"
            )
    if _preservation_confirmation_required(observation):
        blockers.append(
            "preservation_confirmation_required:"
            f"{len(_preservation_risks(observation))}"
        )
    if _formula_frontier_confirmation_required(observation):
        blockers.append(
            "formula_frontier_confirmation_required:"
            f"{len(observation.get('unresolved_formula_frontiers') or [])}"
        )
    if _scope_review_confirmation_required(observation):
        blockers.append(
            "scope_review_confirmation_required:"
            f"{len(_scope_review_risks(observation))}"
        )
    formula_obligations = observation.get("formula_error_obligations") or {}
    for cell in formula_obligations.get("unresolved_cells") or []:
        blockers.append(f"declared_formula_error_unresolved:{cell}")
    for violation in observation.get("declared_preserve_violations") or []:
        blockers.append(
            "declared_preserve_violation:"
            f"{violation.get('cell') or 'unknown'}"
        )
    declared_effect = observation.get("declared_effect_observation") or {}
    if declared_effect.get("status") == "mismatch":
        reasons = sorted(
            {
                str(item.get("code") or "unknown")
                for item in declared_effect.get("mismatches") or []
                if isinstance(item, dict)
            },
            key=str.casefold,
        )
        blockers.append(
            "declared_effect_mismatch:"
            + (",".join(reasons) if reasons else "unknown")
        )
    scope_reconciliation = observation.get("write_scope_reconciliation") or {}
    if scope_reconciliation.get("status") in {"mismatch", "needs_reconciliation"}:
        reasons = sorted(
            {
                str(item.get("code") or "unknown")
                for item in scope_reconciliation.get("issues") or []
                if isinstance(item, dict)
            },
            key=str.casefold,
        )
        blockers.append(
            "write_scope_reconciliation:"
            + (",".join(reasons) if reasons else "unknown")
        )
    return blockers


def _declared_effect_mismatch(observation: dict[str, Any] | None) -> bool:
    if not isinstance(observation, dict):
        return False
    declared_effect = observation.get("declared_effect_observation")
    return bool(
        isinstance(declared_effect, dict)
        and declared_effect.get("status") == "mismatch"
    )


def _write_scope_reconciliation_blocks(
    observation: dict[str, Any] | None,
) -> bool:
    if not isinstance(observation, dict):
        return False
    report = observation.get("write_scope_reconciliation")
    return bool(
        isinstance(report, dict)
        and report.get("status") in {"mismatch", "needs_reconciliation"}
    )


def _formula_error_obligation_blocks(
    observation: dict[str, Any] | None,
) -> bool:
    if not isinstance(observation, dict):
        return False
    report = observation.get("formula_error_obligations")
    return bool(
        isinstance(report, dict)
        and report.get("unresolved_cells")
    )


def _preservation_risks(observation: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(observation, dict):
        return []
    return [
        risk
        for artifact in observation.get("artifacts") or []
        if isinstance(artifact, dict)
        for risk in ((artifact.get("workbook_diff") or {}).get("preservation_risks") or [])
        if isinstance(risk, dict)
    ]


def _scope_review_risks(
    observation: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    if not isinstance(observation, dict):
        return []
    report = observation.get("write_scope_reconciliation") or {}
    return [
        item
        for item in report.get("review_risks") or []
        if isinstance(item, dict)
    ]


def _preservation_confirmation_required(observation: dict[str, Any] | None) -> bool:
    if not _preservation_risks(observation):
        return False
    confirmation = (
        observation.get("preservation_confirmation")
        if isinstance(observation, dict)
        else {}
    )
    return not bool(isinstance(confirmation, dict) and confirmation.get("accepted"))


def _formula_frontier_confirmation_required(
    observation: dict[str, Any] | None,
) -> bool:
    if not isinstance(observation, dict) or not observation.get(
        "unresolved_formula_frontiers"
    ):
        return False
    confirmation = observation.get("preservation_confirmation")
    return not bool(isinstance(confirmation, dict) and confirmation.get("accepted"))


def _scope_review_confirmation_required(
    observation: dict[str, Any] | None,
) -> bool:
    if not _scope_review_risks(observation):
        return False
    confirmation = (
        observation.get("preservation_confirmation")
        if isinstance(observation, dict)
        else {}
    )
    return not bool(isinstance(confirmation, dict) and confirmation.get("accepted"))


def _allowed_revision_cells(observation: dict[str, Any] | None) -> list[str]:
    """Return exact repair cells only when every blocker is cell-local.

    Operand references explain a formula failure but are not repair targets.
    When execution, artifact, or preservation failures also exist, the runtime
    does not pretend that a complete safe repair scope can be inferred.
    """

    if not isinstance(observation, dict):
        return []
    blockers = [str(item) for item in observation.get("factual_blockers") or []]
    if not blockers or any(
        not item.startswith(
            (
                "proven_formula_issue:",
                "formula_error_cells:",
                "declared_preserve_violation:",
                "formula_frontier_confirmation_required:",
                "scope_review_confirmation_required:",
                "declared_formula_error_unresolved:",
            )
        )
        for item in blockers
    ):
        return []
    cells: set[str] = set()
    for artifact in observation.get("artifacts") or []:
        if not isinstance(artifact, dict):
            continue
        for cell in _blocking_formula_error_cells(artifact):
            text = str(cell or "").strip()
            if "!" in text:
                cells.add(text)
        workbook_diff = artifact.get("workbook_diff") or {}
        for issue in workbook_diff.get("proven_formula_issues") or []:
            text = str((issue or {}).get("cell") or "").strip()
            if "!" in text:
                cells.add(text)
    for violation in observation.get("declared_preserve_violations") or []:
        text = str((violation or {}).get("cell") or "").strip()
        if "!" in text:
            cells.add(text)
    for frontier in observation.get("unresolved_formula_frontiers") or []:
        text = str((frontier or {}).get("cell") or "").strip()
        if "!" in text:
            cells.add(text)
    for risk in _scope_review_risks(observation):
        text = str((risk or {}).get("cell") or "").strip()
        if "!" in text:
            cells.add(text)
    obligations = observation.get("formula_error_obligations") or {}
    for cell in obligations.get("unresolved_cells") or []:
        text = str(cell or "").strip()
        if "!" in text:
            cells.add(text)
    return sorted(cells, key=str.casefold)


def _ground_formula_frontiers(
    workspace_root: Path,
    *,
    max_frontiers: int = 80,
) -> list[dict[str, Any]]:
    from .workbook_public_profile import compact_sheet_structure

    result: list[dict[str, Any]] = []
    workbooks = sorted(
        path
        for path in workspace_root.iterdir()
        if path.is_file()
        and path.suffix.casefold() in {".xlsx", ".xlsm", ".xltx", ".xltm"}
        and path.stat().st_size <= 80_000_000
    )
    for path in workbooks:
        workbook = load_workbook(path, data_only=False, keep_links=False)
        try:
            for worksheet in workbook.worksheets:
                structure = compact_sheet_structure(worksheet)
                for frontier in structure.get("formula_frontiers") or []:
                    examples = {
                        str(item.get("cell") or ""): item
                        for item in frontier.get("examples") or []
                        if isinstance(item, dict)
                    }
                    for coordinate in frontier.get("candidate_cells") or []:
                        example = examples.get(str(coordinate), {})
                        result.append(
                            {
                                "workbook": path.name,
                                "sheet": worksheet.title,
                                "coordinate": str(coordinate),
                                "cell": f"{worksheet.title}!{coordinate}",
                                "source": str(example.get("source") or ""),
                                "translated_formula": str(
                                    example.get("translated_formula") or ""
                                ),
                                "evidence": list(frontier.get("evidence") or []),
                                "authority": "same_model_local_confirmation_or_revision",
                            }
                        )
                        if len(result) >= max_frontiers:
                            return result
        finally:
            workbook.close()
    return result


def _static_revision_scope_preflight(
    tree: ast.AST,
    *,
    parent: dict[str, Any],
    workspace_root: Path,
    allowed_cells: list[str],
) -> dict[str, Any]:
    parent_path = Path(str(parent.get("probe_dir") or "")) / "c.py"
    if not parent_path.is_file():
        return {"applicable": False, "reason": "parent_script_missing"}
    try:
        parent_tree = ast.parse(
            parent_path.read_text(encoding="utf-8"),
            filename="<processing-parent-candidate>",
            mode="exec",
        )
    except (OSError, SyntaxError):
        return {"applicable": False, "reason": "parent_script_unparseable"}
    current = _literal_workbook_write_cells(tree, workspace_root=workspace_root)
    previous = _literal_workbook_write_cells(parent_tree, workspace_root=workspace_root)
    allowed = {str(item).casefold() for item in allowed_cells}
    new_writes = sorted(current - previous, key=str.casefold)
    outside = [item for item in new_writes if item.casefold() not in allowed]
    return {
        "schema_version": "dataflow.processing.static_revision_scope.v1",
        "applicable": True,
        "allowed_cells": list(allowed_revision_cells for allowed_revision_cells in allowed_cells),
        "parent_literal_write_count": len(previous),
        "revision_literal_write_count": len(current),
        "new_literal_writes": new_writes,
        "new_writes_outside_allowed_cells": outside,
        "policy": (
            "only newly introduced literal cell writes can be rejected before execution; "
            "dynamic writes remain subject to post-execution parent/child diff"
        ),
    }


def _literal_workbook_write_cells(
    tree: ast.AST,
    *,
    workspace_root: Path,
) -> set[str]:
    default_sheet = ""
    workbooks = sorted(
        path
        for path in workspace_root.iterdir()
        if path.is_file()
        and path.suffix.casefold() in {".xlsx", ".xlsm", ".xltx", ".xltm"}
    )
    if len(workbooks) == 1:
        workbook = load_workbook(workbooks[0], read_only=True, data_only=False, keep_links=False)
        try:
            if len(workbook.sheetnames) == 1:
                default_sheet = str(workbook.sheetnames[0])
        finally:
            workbook.close()
    worksheet_names: dict[str, str] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        target = node.targets[0]
        if not isinstance(target, ast.Name):
            continue
        value = node.value
        if (
            isinstance(value, ast.Subscript)
            and isinstance(value.slice, ast.Constant)
            and isinstance(value.slice.value, str)
        ):
            worksheet_names[target.id] = str(value.slice.value)
        elif isinstance(value, ast.Attribute) and value.attr == "active" and default_sheet:
            worksheet_names[target.id] = default_sheet

    result: set[str] = set()
    for node in ast.walk(tree):
        targets: list[ast.AST] = []
        if isinstance(node, ast.Assign):
            targets.extend(node.targets)
        elif isinstance(node, ast.AnnAssign):
            targets.append(node.target)
        elif isinstance(node, ast.AugAssign):
            targets.append(node.target)
        for target in targets:
            cell_node = target.value if isinstance(target, ast.Attribute) else target
            if not isinstance(cell_node, ast.Subscript):
                continue
            if isinstance(cell_node.value, ast.Name):
                sheet_name = worksheet_names.get(cell_node.value.id, default_sheet)
            elif (
                isinstance(cell_node.value, ast.Attribute)
                and cell_node.value.attr == "active"
            ):
                sheet_name = default_sheet
            else:
                continue
            if not sheet_name:
                continue
            coordinate = (
                str(cell_node.slice.value)
                if isinstance(cell_node.slice, ast.Constant)
                and isinstance(cell_node.slice.value, str)
                else ""
            )
            if _SIMPLE_CELL_REFERENCE_RE.fullmatch(coordinate):
                result.add(f"{sheet_name}!{coordinate.replace('$', '').upper()}")
    return result


def _ground_declared_preserve_ranges(
    workspace_root: Path,
    task_contract: dict[str, Any] | None,
    *,
    max_cells: int = 20_000,
) -> list[dict[str, str]]:
    if not isinstance(task_contract, dict):
        return []
    preserve_targets = task_contract.get("preserve_targets")
    if not isinstance(preserve_targets, list):
        return []
    workbooks = sorted(
        path
        for path in workspace_root.iterdir()
        if path.is_file()
        and path.suffix.casefold() in {".xlsx", ".xlsm", ".xltx", ".xltm"}
    )
    if len(workbooks) != 1:
        return []
    workbook = load_workbook(workbooks[0], read_only=True, data_only=False, keep_links=False)
    try:
        if len(workbook.sheetnames) != 1:
            return []
        sheet_name = str(workbook.sheetnames[0])
    finally:
        workbook.close()
    grounded: list[dict[str, str]] = []
    cell_total = 0
    for target in preserve_targets:
        text = str(target or "")
        for match in _BARE_A1_RANGE_RE.finditer(text):
            coordinate = match.group("range").replace("$", "").upper()
            try:
                min_col, min_row, max_col, max_row = range_boundaries(coordinate)
            except ValueError:
                continue
            count = (max_col - min_col + 1) * (max_row - min_row + 1)
            if count <= 0 or cell_total + count > max_cells:
                continue
            cell_total += count
            grounded.append(
                {
                    "workbook": workbooks[0].name,
                    "sheet": sheet_name,
                    "range": coordinate,
                    "source_text": _bounded_text(text, 240),
                    "authority": "exact_model_declared_preserve_range",
                }
            )
    unique: dict[tuple[str, str, str], dict[str, str]] = {}
    for item in grounded:
        key = (
            item["workbook"].casefold(),
            item["sheet"].casefold(),
            item["range"].casefold(),
        )
        unique.setdefault(key, item)
    return list(unique.values())


def _ground_inspection_record(
    workspace_root: Path,
    *,
    workbook: str,
    sheet: str,
    coordinate: str,
) -> dict[str, Any] | None:
    """Ground one exact sheet page that was actually returned by a tool."""

    workbook_name = Path(str(workbook or "")).name
    workbook_path = (workspace_root / workbook_name).resolve()
    root = workspace_root.resolve()
    if (
        not workbook_name
        or root not in workbook_path.parents
        or not workbook_path.is_file()
        or workbook_path.suffix.casefold() not in {".xlsx", ".xlsm", ".xltx", ".xltm"}
    ):
        return None
    normalized = str(coordinate or "").strip().replace("$", "").upper()
    if not _BARE_A1_RANGE_RE.fullmatch(normalized):
        return None
    try:
        min_col, min_row, max_col, max_row = range_boundaries(normalized)
    except ValueError:
        return None
    # ``record_sheet_inspection`` is called only after ``inspect_sheet`` has
    # successfully returned this exact page. Reopening a large workbook here
    # would duplicate the tool's I/O merely to revalidate the sheet name.
    sheet_name = str(sheet or "").strip()
    if not sheet_name:
        return None
    return {
        "workbook": workbook_name,
        "sheet": sheet_name,
        "range": normalized,
        "min_col": min_col,
        "min_row": min_row,
        "max_col": max_col,
        "max_row": max_row,
        "source": "inspect_sheet",
        "authority": "exact_range_returned_to_active_model_session",
    }


_DECLARED_CHANGE_MODES = {"fill_blank", "replace", "format", "structure", "create"}


def _ground_declared_write_targets(
    workspace_root: Path,
    task_contract: dict[str, Any] | None,
) -> tuple[list[dict[str, Any]], bool, list[str]]:
    """Ground only exact, typed model-declared workbook write targets.

    Missing or legacy declarations never become blockers.  They merely make
    the comparison incomplete, preserving compatibility with non-workbook and
    format-repair paths.  No target is inferred from task prose here.
    """

    if not isinstance(task_contract, dict):
        return [], False, []
    raw_targets = task_contract.get("write_targets")
    if not isinstance(raw_targets, list) or not raw_targets:
        return [], False, []
    workbooks = sorted(
        path
        for path in workspace_root.iterdir()
        if path.is_file()
        and path.suffix.casefold() in {".xlsx", ".xlsm", ".xltx", ".xltm"}
    )
    if len(workbooks) != 1:
        return [], False, ["write_effect_requires_one_source_workbook"]

    workbook = load_workbook(
        workbooks[0],
        read_only=True,
        data_only=False,
        keep_links=False,
    )
    try:
        sheet_lookup = {str(name).casefold(): str(name) for name in workbook.sheetnames}
    finally:
        workbook.close()

    grounded: list[dict[str, Any]] = []
    issues: list[str] = []
    for index, raw in enumerate(raw_targets):
        prefix = f"write_target_{index + 1}"
        if not isinstance(raw, dict):
            issues.append(f"{prefix}_not_an_object")
            continue
        mode = str(raw.get("change_mode") or "").strip().casefold()
        if mode not in _DECLARED_CHANGE_MODES:
            issues.append(f"{prefix}_missing_or_invalid_change_mode")
            continue
        requested_sheet = str(raw.get("sheet") or "").strip()
        sheet_name = sheet_lookup.get(requested_sheet.casefold())
        if sheet_name is None:
            if mode in {"create", "structure"} and requested_sheet:
                sheet_name = requested_sheet
            else:
                issues.append(f"{prefix}_sheet_not_found")
                continue
        coordinate = str(raw.get("range") or "").strip().replace("$", "").upper()
        if not _BARE_A1_RANGE_RE.fullmatch(coordinate):
            issues.append(f"{prefix}_range_not_exact_a1")
            continue
        try:
            min_col, min_row, max_col, max_row = range_boundaries(coordinate)
        except ValueError:
            issues.append(f"{prefix}_range_not_exact_a1")
            continue
        grounded.append(
            {
                "workbook": workbooks[0].name,
                "sheet": sheet_name,
                "range": coordinate,
                "change_mode": mode,
                "status": str(raw.get("status") or "candidate").strip().casefold(),
                "reason": _bounded_text(raw.get("reason"), 300),
                "min_col": min_col,
                "min_row": min_row,
                "max_col": max_col,
                "max_row": max_row,
                "authority": "model_declared_expected_effect_not_task_semantics",
            }
        )

    unique: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for item in grounded:
        key = (
            str(item["workbook"]).casefold(),
            str(item["sheet"]).casefold(),
            str(item["range"]).casefold(),
            str(item["change_mode"]).casefold(),
        )
        unique.setdefault(key, item)
    grounded = list(unique.values())
    complete = bool(grounded) and not issues
    return grounded, complete, issues


def _ground_formula_error_targets(
    workspace_root: Path,
    task_contract: dict[str, Any] | None,
    *,
    max_cells: int = 2000,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Ground only formula-error ranges the model explicitly takes responsibility for.

    Existing error markers are source facts, not automatic task obligations.  A
    target is therefore accepted only from the typed model contract; no task
    prose, filename, profile hint, or runtime heuristic can create one.
    """

    if not isinstance(task_contract, dict):
        return [], []
    raw_targets = task_contract.get("formula_error_targets")
    if not isinstance(raw_targets, list) or not raw_targets:
        return [], []
    workbooks = sorted(
        path
        for path in workspace_root.iterdir()
        if path.is_file()
        and path.suffix.casefold() in {".xlsx", ".xlsm", ".xltx", ".xltm"}
    )
    if len(workbooks) != 1:
        return [], ["formula_error_targets_require_one_source_workbook"]
    workbook = load_workbook(
        workbooks[0],
        read_only=True,
        data_only=False,
        keep_links=False,
    )
    try:
        sheet_lookup = {str(name).casefold(): str(name) for name in workbook.sheetnames}
    finally:
        workbook.close()

    grounded: list[dict[str, Any]] = []
    issues: list[str] = []
    cell_total = 0
    for index, raw in enumerate(raw_targets[:80]):
        prefix = f"formula_error_target_{index + 1}"
        if not isinstance(raw, dict):
            issues.append(f"{prefix}_not_an_object")
            continue
        requested_sheet = str(raw.get("sheet") or "").strip()
        sheet_name = sheet_lookup.get(requested_sheet.casefold())
        if sheet_name is None:
            issues.append(f"{prefix}_sheet_not_found")
            continue
        coordinate = str(raw.get("range") or "").strip().replace("$", "").upper()
        if not _BARE_A1_RANGE_RE.fullmatch(coordinate):
            issues.append(f"{prefix}_range_not_exact_a1")
            continue
        try:
            min_col, min_row, max_col, max_row = range_boundaries(coordinate)
        except ValueError:
            issues.append(f"{prefix}_range_not_exact_a1")
            continue
        cell_count = (max_col - min_col + 1) * (max_row - min_row + 1)
        if cell_count <= 0 or cell_total + cell_count > max_cells:
            issues.append(f"{prefix}_cell_budget_exceeded")
            continue
        reason = str(raw.get("reason") or "").strip()
        if not reason:
            issues.append(f"{prefix}_reason_required")
            continue
        cell_total += cell_count
        grounded.append(
            {
                "workbook": workbooks[0].name,
                "sheet": sheet_name,
                "range": coordinate,
                "reason": _bounded_text(reason, 400),
                "min_col": min_col,
                "min_row": min_row,
                "max_col": max_col,
                "max_row": max_row,
                "authority": "model_declared_existing_formula_error_obligation",
            }
        )
    unique: dict[tuple[str, str], dict[str, Any]] = {}
    for item in grounded:
        key = (str(item["sheet"]).casefold(), str(item["range"]).casefold())
        unique.setdefault(key, item)
    return list(unique.values()), issues


def _formula_error_markers(value: Any) -> set[str]:
    if not isinstance(value, str):
        return set()
    upper = value.upper()
    return {marker for marker in _FORMULA_ERROR_MARKERS if marker in upper}


def _observe_formula_error_obligations(
    observation: dict[str, Any],
    *,
    workspace_root: Path,
    declared_targets: list[dict[str, Any]],
    grounding_issues: list[str],
) -> dict[str, Any]:
    """Check only model-claimed source error cells against the executed artifact."""

    public_targets = [_public_range_record(item) for item in declared_targets]
    if not declared_targets:
        return {
            "schema_version": "dataflow.processing.formula_error_obligations.v1",
            "status": "not_declared",
            "targets": [],
            "grounding_issues": list(grounding_issues),
            "source_error_cells": [],
            "resolved_cells": [],
            "unresolved_cells": [],
            "authority": "not_applicable",
        }

    probe_dir = Path(str(observation.get("probe_dir") or ""))
    source_workbooks = sorted(
        path
        for path in workspace_root.iterdir()
        if path.is_file()
        and path.suffix.casefold() in {".xlsx", ".xlsm", ".xltx", ".xltm"}
    )
    source_errors: set[str] = set()
    resolved: set[str] = set()
    unresolved: set[str] = set()
    targets_without_source_error: list[dict[str, Any]] = []
    comparable_artifacts = 0

    for artifact in observation.get("artifacts") or []:
        if not isinstance(artifact, dict) or artifact.get("kind") != "workbook":
            continue
        candidate_path = probe_dir / "o" / str(artifact.get("name") or "")
        if not candidate_path.is_file():
            continue
        source_path = _select_source_workbook(source_workbooks, candidate_path)
        if source_path is None:
            continue
        comparable_artifacts += 1
        source_book = load_workbook(
            source_path,
            read_only=True,
            data_only=False,
            keep_links=False,
        )
        candidate_book = load_workbook(
            candidate_path,
            read_only=True,
            data_only=False,
            keep_links=False,
        )
        try:
            for target in declared_targets:
                sheet_name = str(target.get("sheet") or "")
                target_error_count = 0
                if (
                    sheet_name not in source_book.sheetnames
                    or sheet_name not in candidate_book.sheetnames
                ):
                    continue
                source_sheet = source_book[sheet_name]
                candidate_sheet = candidate_book[sheet_name]
                for row in range(
                    int(target.get("min_row") or 0),
                    int(target.get("max_row") or 0) + 1,
                ):
                    for column in range(
                        int(target.get("min_col") or 0),
                        int(target.get("max_col") or 0) + 1,
                    ):
                        source_markers = _formula_error_markers(
                            source_sheet.cell(row=row, column=column).value
                        )
                        if not source_markers:
                            continue
                        target_error_count += 1
                        cell_id = (
                            f"{sheet_name}!"
                            f"{candidate_sheet.cell(row=row, column=column).coordinate}"
                        )
                        source_errors.add(cell_id)
                        candidate_markers = _formula_error_markers(
                            candidate_sheet.cell(row=row, column=column).value
                        )
                        if candidate_markers:
                            unresolved.add(cell_id)
                        else:
                            resolved.add(cell_id)
                if not target_error_count:
                    targets_without_source_error.append(_public_range_record(target))
        finally:
            source_book.close()
            candidate_book.close()

    if unresolved:
        status = "unresolved"
    elif source_errors:
        status = "resolved"
    elif comparable_artifacts:
        status = "no_literal_source_error_in_declared_range"
    else:
        status = "unverifiable"
    return {
        "schema_version": "dataflow.processing.formula_error_obligations.v1",
        "status": status,
        "targets": public_targets,
        "grounding_issues": list(grounding_issues),
        "comparable_artifact_count": comparable_artifacts,
        "source_error_cells": sorted(source_errors, key=str.casefold),
        "resolved_cells": sorted(resolved, key=str.casefold),
        "unresolved_cells": sorted(unresolved, key=str.casefold),
        "targets_without_literal_source_error": targets_without_source_error[:40],
        "authority": (
            "model_claimed_source_error_ranges_compared_with_the_executed_artifact; "
            "unclaimed_source_errors_never_block"
        ),
    }


def _ground_harness_write_hints(
    workspace_root: Path,
    raw_hints: Any,
) -> list[dict[str, Any]]:
    """Ground exact r5.2 profile ranges without changing their advisory status."""

    if not isinstance(raw_hints, list) or not raw_hints:
        return []
    workbooks = sorted(
        path
        for path in workspace_root.iterdir()
        if path.is_file()
        and path.suffix.casefold() in {".xlsx", ".xlsm", ".xltx", ".xltm"}
    )
    if len(workbooks) != 1:
        return []
    workbook = load_workbook(
        workbooks[0],
        read_only=True,
        data_only=False,
        keep_links=False,
    )
    try:
        sheet_lookup = {str(name).casefold(): str(name) for name in workbook.sheetnames}
    finally:
        workbook.close()

    grounded: list[dict[str, Any]] = []
    for raw in raw_hints[:80]:
        if not isinstance(raw, dict):
            continue
        requested_sheet = str(raw.get("sheet") or "").strip()
        sheet_name = sheet_lookup.get(requested_sheet.casefold())
        coordinate = str(raw.get("range") or "").strip().replace("$", "").upper()
        if sheet_name is None or not _BARE_A1_RANGE_RE.fullmatch(coordinate):
            continue
        try:
            min_col, min_row, max_col, max_row = range_boundaries(coordinate)
        except ValueError:
            continue
        grounded.append(
            {
                "workbook": workbooks[0].name,
                "sheet": sheet_name,
                "range": coordinate,
                "confidence": _bounded_text(raw.get("confidence") or "candidate", 40),
                "evidence": [
                    _bounded_text(item, 120) for item in raw.get("evidence") or []
                ][:12],
                "source": _bounded_text(raw.get("source") or "r5.2_public_profile", 80),
                "min_col": min_col,
                "min_row": min_row,
                "max_col": max_col,
                "max_row": max_row,
                "authority": "advisory_search_hint_not_task_semantics",
            }
        )
    unique: dict[tuple[str, str], dict[str, Any]] = {}
    for item in grounded:
        key = (str(item["sheet"]).casefold(), str(item["range"]).casefold())
        unique.setdefault(key, item)
    return list(unique.values())


_SEARCH_HINT_DECISIONS = {"write", "no_change", "unresolved"}


def _ground_harness_hint_decisions(
    workspace_root: Path,
    task_contract: dict[str, Any] | None,
) -> tuple[list[dict[str, Any]], list[str]]:
    if not isinstance(task_contract, dict):
        return [], []
    raw_decisions = task_contract.get("search_hint_decisions")
    if not isinstance(raw_decisions, list) or not raw_decisions:
        return [], []
    workbooks = sorted(
        path
        for path in workspace_root.iterdir()
        if path.is_file()
        and path.suffix.casefold() in {".xlsx", ".xlsm", ".xltx", ".xltm"}
    )
    if len(workbooks) != 1:
        return [], ["search_hint_decisions_require_one_source_workbook"]
    workbook = load_workbook(
        workbooks[0],
        read_only=True,
        data_only=False,
        keep_links=False,
    )
    try:
        sheet_lookup = {str(name).casefold(): str(name) for name in workbook.sheetnames}
    finally:
        workbook.close()

    grounded: list[dict[str, Any]] = []
    issues: list[str] = []
    for index, raw in enumerate(raw_decisions[:80]):
        prefix = f"search_hint_decision_{index + 1}"
        if not isinstance(raw, dict):
            issues.append(f"{prefix}_not_an_object")
            continue
        decision = str(raw.get("decision") or "").strip().casefold()
        if decision == "preserve":
            decision = "no_change"
        if decision not in _SEARCH_HINT_DECISIONS:
            issues.append(f"{prefix}_invalid_decision")
            continue
        requested_sheet = str(raw.get("sheet") or "").strip()
        sheet_name = sheet_lookup.get(requested_sheet.casefold())
        if sheet_name is None:
            issues.append(f"{prefix}_sheet_not_found")
            continue
        coordinate = str(raw.get("range") or "").strip().replace("$", "").upper()
        if not _BARE_A1_RANGE_RE.fullmatch(coordinate):
            issues.append(f"{prefix}_range_not_exact_a1")
            continue
        try:
            min_col, min_row, max_col, max_row = range_boundaries(coordinate)
        except ValueError:
            issues.append(f"{prefix}_range_not_exact_a1")
            continue
        reason = _bounded_text(raw.get("reason"), 300)
        if not reason.strip():
            issues.append(f"{prefix}_reason_required")
        grounded.append(
            {
                "workbook": workbooks[0].name,
                "sheet": sheet_name,
                "range": coordinate,
                "decision": decision,
                "reason": reason,
                "min_col": min_col,
                "min_row": min_row,
                "max_col": max_col,
                "max_row": max_row,
                "authority": "model_review_of_advisory_search_hint",
            }
        )
    unique: dict[tuple[str, str, str], dict[str, Any]] = {}
    for item in grounded:
        key = (
            str(item["sheet"]).casefold(),
            str(item["range"]).casefold(),
            str(item["decision"]).casefold(),
        )
        unique.setdefault(key, item)
    return list(unique.values()), issues


def _public_range_record(item: dict[str, Any]) -> dict[str, Any]:
    return {
        key: value
        for key, value in item.items()
        if key not in {"min_col", "min_row", "max_col", "max_row"}
    }


def _range_records_overlap(left: dict[str, Any], right: dict[str, Any]) -> bool:
    return bool(
        str(left.get("sheet") or "").casefold()
        == str(right.get("sheet") or "").casefold()
        and int(left.get("min_col") or 0) <= int(right.get("max_col") or 0)
        and int(right.get("min_col") or 0) <= int(left.get("max_col") or 0)
        and int(left.get("min_row") or 0) <= int(right.get("max_row") or 0)
        and int(right.get("min_row") or 0) <= int(left.get("max_row") or 0)
    )


def _range_records_exactly_match(
    left: dict[str, Any],
    right: dict[str, Any],
) -> bool:
    return bool(
        str(left.get("sheet") or "").casefold()
        == str(right.get("sheet") or "").casefold()
        and int(left.get("min_col") or 0) == int(right.get("min_col") or 0)
        and int(left.get("min_row") or 0) == int(right.get("min_row") or 0)
        and int(left.get("max_col") or 0) == int(right.get("max_col") or 0)
        and int(left.get("max_row") or 0) == int(right.get("max_row") or 0)
    )


def _range_record_contains_range(
    outer: dict[str, Any],
    inner: dict[str, Any],
) -> bool:
    return bool(
        str(outer.get("sheet") or "").casefold()
        == str(inner.get("sheet") or "").casefold()
        and int(outer.get("min_col") or 0) <= int(inner.get("min_col") or 0)
        and int(outer.get("min_row") or 0) <= int(inner.get("min_row") or 0)
        and int(outer.get("max_col") or 0) >= int(inner.get("max_col") or 0)
        and int(outer.get("max_row") or 0) >= int(inner.get("max_row") or 0)
    )


def _scope_evidence_range(raw: dict[str, Any]) -> dict[str, Any] | None:
    sheet = str(raw.get("sheet") or "").strip()
    coordinate = str(raw.get("range") or "").strip().replace("$", "").upper()
    if not sheet or not _BARE_A1_RANGE_RE.fullmatch(coordinate):
        return None
    try:
        min_col, min_row, max_col, max_row = range_boundaries(coordinate)
    except ValueError:
        return None
    return {
        "workbook": Path(str(raw.get("workbook") or "")).name,
        "sheet": sheet,
        "range": coordinate,
        "min_col": min_col,
        "min_row": min_row,
        "max_col": max_col,
        "max_row": max_row,
    }


def _ground_scope_confirmation_evidence(
    *,
    public_task: str,
    inspection_records: list[dict[str, Any]],
    scope_risks: list[dict[str, Any]],
    raw_evidence: Any,
) -> dict[str, Any]:
    """Validate provenance for a same-model scope-risk confirmation.

    The runtime verifies only that the cited task text or sheet page was
    genuinely available and that it covers every disputed cell. It does not
    decide whether the model's interpretation of those facts is correct.
    """

    required_cells = sorted(
        {
            str(item.get("cell") or "")
            for item in scope_risks
            if str(item.get("cell") or "")
        },
        key=str.casefold,
    )
    if not scope_risks:
        return {
            "valid": True,
            "required_risk_cells": [],
            "evidence": [],
            "issues": [],
        }
    if not isinstance(raw_evidence, list) or not raw_evidence:
        return {
            "valid": False,
            "required_risk_cells": required_cells,
            "evidence": [],
            "issues": ["confirmation_evidence_required_for_scope_risk"],
        }

    grounded: list[dict[str, Any]] = []
    issues: list[str] = []
    task_text = str(public_task or "")
    task_text_folded = task_text.casefold()
    for index, raw in enumerate(raw_evidence):
        prefix = f"confirmation_evidence_{index + 1}"
        if not isinstance(raw, dict):
            issues.append(f"{prefix}_not_an_object")
            continue
        record = _scope_evidence_range(raw)
        if record is None:
            issues.append(f"{prefix}_requires_exact_sheet_and_a1_range")
            continue
        reason = str(raw.get("reason") or "").strip()
        if len(reason) < 20:
            issues.append(f"{prefix}_requires_specific_reason")
            continue
        source = str(raw.get("source") or "").strip().casefold()
        if source == "inspect_sheet":
            matching = next(
                (
                    item
                    for item in inspection_records
                    if (
                        not record["workbook"]
                        or str(item.get("workbook") or "").casefold()
                        == record["workbook"].casefold()
                    )
                    and _range_record_contains_range(item, record)
                ),
                None,
            )
            if matching is None:
                issues.append(f"{prefix}_range_was_not_inspected")
                continue
            authority = "recorded_inspect_sheet_coverage"
            quote = ""
        elif source == "public_task":
            quote = str(raw.get("quote") or "").strip()
            normalized_quote = quote.replace("$", "").upper()
            if (
                len(quote) < 8
                or quote.casefold() not in task_text_folded
                or record["range"] not in normalized_quote
            ):
                issues.append(f"{prefix}_quote_not_exact_public_range_evidence")
                continue
            authority = "exact_quote_from_public_task"
        else:
            issues.append(f"{prefix}_invalid_source")
            continue
        grounded.append(
            {
                **record,
                "source": source,
                "quote": _bounded_text(quote, 400) if quote else "",
                "reason": _bounded_text(reason, 600),
                "authority": authority,
            }
        )

    uncovered = [
        cell
        for cell in required_cells
        if not any(_declared_target_contains_cell(item, cell) for item in grounded)
    ]
    if uncovered:
        issues.append("scope_risk_cells_not_covered:" + ",".join(uncovered[:40]))
    return {
        "valid": bool(grounded and not issues),
        "required_risk_cells": required_cells,
        "evidence": [_public_range_record(item) for item in grounded],
        "issues": issues,
    }


def _range_intersection(
    left: dict[str, Any],
    right: dict[str, Any],
) -> dict[str, Any] | None:
    if not _range_records_overlap(left, right):
        return None
    min_col = max(int(left.get("min_col") or 0), int(right.get("min_col") or 0))
    min_row = max(int(left.get("min_row") or 0), int(right.get("min_row") or 0))
    max_col = min(int(left.get("max_col") or 0), int(right.get("max_col") or 0))
    max_row = min(int(left.get("max_row") or 0), int(right.get("max_row") or 0))
    start = f"{get_column_letter(min_col)}{min_row}"
    end = f"{get_column_letter(max_col)}{max_row}"
    return {
        "sheet": str(left.get("sheet") or ""),
        "range": start if start == end else f"{start}:{end}",
        "model_range": str(left.get("range") or ""),
        "harness_range": str(right.get("range") or ""),
        "authority": "model_profile_consensus_locator_not_mandatory_write",
    }


def _observed_change_samples(observation: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        change
        for artifact in observation.get("artifacts") or []
        if isinstance(artifact, dict) and artifact.get("kind") == "workbook"
        for change in ((artifact.get("workbook_diff") or {}).get("changed_cells") or [])
        if isinstance(change, dict)
    ]


def _range_observed_change_count(
    observation: dict[str, Any],
    target: dict[str, Any],
) -> int:
    count = 0
    found_complete_scan = False
    for artifact in observation.get("artifacts") or []:
        if not isinstance(artifact, dict) or artifact.get("kind") != "workbook":
            continue
        scope_scan = (artifact.get("workbook_diff") or {}).get("write_scope_scan") or {}
        for item in scope_scan.get("range_hit_counts") or []:
            if not isinstance(item, dict):
                continue
            if (
                str(item.get("sheet") or "").casefold()
                == str(target.get("sheet") or "").casefold()
                and str(item.get("range") or "").casefold()
                == str(target.get("range") or "").casefold()
            ):
                count += int(item.get("changed_cell_count") or 0)
                found_complete_scan = bool(scope_scan.get("scan_complete"))
    if found_complete_scan:
        return count
    return sum(
        1
        for change in _observed_change_samples(observation)
        if _declared_target_contains_cell(target, str(change.get("cell") or ""))
    )


def _scope_review_risk(
    change: dict[str, Any],
    *,
    declared_targets: list[dict[str, Any]],
    harness_hints: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Return a factual model/profile divergence worth one same-model review."""

    if not harness_hints:
        return None
    cell = str(change.get("cell") or "")
    if not cell:
        return None
    model_matches = [
        target
        for target in declared_targets
        if _declared_target_contains_cell(target, cell)
    ]
    hint_matches = [
        hint
        for hint in harness_hints
        if _declared_target_contains_cell(hint, cell)
    ]
    if hint_matches and not model_matches:
        code = "observed_write_supported_only_by_harness_hint"
    elif (
        model_matches
        and not hint_matches
        and bool(change.get("value_changed"))
        and change.get("before_blank") is False
    ):
        code = "high_impact_model_only_write"
    else:
        return None
    return {
        "code": code,
        "cell": cell,
        "before": change.get("before"),
        "after": change.get("after"),
        "value_changed": bool(change.get("value_changed")),
        "style_changed": bool(change.get("style_changed")),
        "model_ranges": [
            str(item.get("range") or "") for item in model_matches
        ],
        "harness_ranges": [
            str(item.get("range") or "") for item in hint_matches
        ],
        "resolution": (
            "inspect the local range, then revise the write declaration or artifact; "
            "if the observed write is intentional, explicitly confirm the exact candidate"
        ),
        "authority": (
            "observed_diff_and_scope_provenance_only; not_a_business_correctness_judgment"
        ),
    }


def _reconcile_write_scope(
    observation: dict[str, Any],
    *,
    declared_targets: list[dict[str, Any]],
    harness_hints: list[dict[str, Any]],
    hint_decisions: list[dict[str, Any]],
    decision_issues: list[str],
) -> dict[str, Any]:
    """Reconcile two uncertain locators without turning either into semantics."""

    consensus = [
        intersection
        for target in declared_targets
        for hint in harness_hints
        if (intersection := _range_intersection(target, hint)) is not None
    ]
    model_only = [
        _public_range_record(target)
        for target in declared_targets
        if not any(_range_records_overlap(target, hint) for hint in harness_hints)
    ]
    review_risks: list[dict[str, Any]] = []
    seen_review_cells: set[tuple[str, str]] = set()
    for change in _observed_change_samples(observation):
        risk = _scope_review_risk(
            change,
            declared_targets=declared_targets,
            harness_hints=harness_hints,
        )
        if risk is None:
            continue
        key = (
            str(risk.get("code") or "").casefold(),
            str(risk.get("cell") or "").casefold(),
        )
        if key in seen_review_cells:
            continue
        seen_review_cells.add(key)
        review_risks.append(risk)
    hint_reviews: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = [
        {
            "code": "invalid_search_hint_decision",
            "detail": issue,
            "authority": "task_contract_schema_fact",
        }
        for issue in decision_issues
    ]
    for decision in hint_decisions:
        if any(
            _range_records_exactly_match(decision, hint)
            for hint in harness_hints
        ):
            continue
        issues.append(
            {
                "code": "search_hint_decision_does_not_match_supplied_hint",
                "sheet": decision.get("sheet"),
                "range": decision.get("range"),
                "authority": "task_contract_must_name_the_exact_supplied_hint",
            }
        )
    for hint in harness_hints:
        overlapping_targets = [
            target for target in declared_targets if _range_records_overlap(target, hint)
        ]
        matching_decisions = [
            decision
            for decision in hint_decisions
            if _range_records_exactly_match(decision, hint)
        ]
        changed_count = _range_observed_change_count(observation, hint)
        if overlapping_targets:
            disposition = "model_profile_consensus"
        elif matching_decisions:
            decision_kinds = {
                str(item.get("decision") or "unresolved")
                for item in matching_decisions
            }
            if len(decision_kinds) > 1:
                issues.append(
                    {
                        "code": "conflicting_search_hint_decisions",
                        "sheet": hint.get("sheet"),
                        "range": hint.get("range"),
                        "decisions": sorted(decision_kinds),
                        "authority": "contradictory_model_dispositions_for_one_exact_hint",
                    }
                )
            decision = matching_decisions[0]
            disposition = str(decision.get("decision") or "unresolved")
            if disposition == "no_change" and changed_count:
                issues.append(
                    {
                        "code": "changed_search_hint_declared_no_change",
                        "sheet": hint.get("sheet"),
                        "range": hint.get("range"),
                        "changed_cell_count": changed_count,
                        "authority": "observed_diff_contradicts_model_hint_decision",
                    }
                )
            elif disposition == "write" and not changed_count:
                issues.append(
                    {
                        "code": "search_hint_declared_write_without_observed_change",
                        "sheet": hint.get("sheet"),
                        "range": hint.get("range"),
                        "authority": "model_decision_not_reflected_in_observed_diff",
                    }
                )
        elif changed_count:
            disposition = "harness_hint_observed_write"
        else:
            disposition = "unreviewed"
            issues.append(
                {
                    "code": "unreviewed_harness_search_hint",
                    "sheet": hint.get("sheet"),
                    "range": hint.get("range"),
                    "authority": "r5.2_profile_locator_requires_model_disposition",
                }
            )
        hint_reviews.append(
            {
                **_public_range_record(hint),
                "disposition": disposition,
                "observed_changed_cell_count": changed_count,
            }
        )

    current_scope_keys = {
        (
            str(item.get("sheet") or "").casefold(),
            str(item.get("range") or "").casefold(),
        )
        for item in [*declared_targets, *harness_hints]
    }
    outside_changes: list[dict[str, Any]] = []
    outside_change_count = 0
    matching_scope_scan_count = 0
    matching_scope_scans_complete = True
    workbook_artifact_count = 0
    for artifact in observation.get("artifacts") or []:
        if not isinstance(artifact, dict) or artifact.get("kind") != "workbook":
            continue
        workbook_artifact_count += 1
        scope_scan = (artifact.get("workbook_diff") or {}).get("write_scope_scan") or {}
        scanned_scope_keys = {
            (
                str(item.get("sheet") or "").casefold(),
                str(item.get("range") or "").casefold(),
            )
            for item in scope_scan.get("scope_ranges") or []
            if isinstance(item, dict)
        }
        if current_scope_keys and scanned_scope_keys == current_scope_keys:
            matching_scope_scan_count += 1
            matching_scope_scans_complete = bool(
                matching_scope_scans_complete and scope_scan.get("scan_complete")
            )
            outside_change_count += int(
                scope_scan.get("outside_scope_change_count") or 0
            )
            outside_changes.extend(scope_scan.get("outside_scope_changes") or [])
    boundary_scan_complete = bool(
        workbook_artifact_count
        and matching_scope_scan_count == workbook_artifact_count
        and matching_scope_scans_complete
    )
    if current_scope_keys and not boundary_scan_complete:
        sampled_outside = [
            change
            for change in _observed_change_samples(observation)
            if not any(
                _declared_target_contains_cell(scope, str(change.get("cell") or ""))
                for scope in [*declared_targets, *harness_hints]
            )
        ]
        outside_change_count = max(outside_change_count, len(sampled_outside))
        outside_changes.extend(sampled_outside)
    if outside_changes:
        issues.append(
            {
                "code": "change_outside_combined_write_envelope",
                "changed_cell_count": outside_change_count,
                "samples": outside_changes[:40],
                "authority": (
                    "full_input_output_cell_diff"
                    if boundary_scan_complete
                    else "bounded_changed_cell_samples_after_scope_update"
                ),
            }
        )

    mismatch_codes = {
        "changed_search_hint_declared_no_change",
        "change_outside_combined_write_envelope",
    }
    if any(str(issue.get("code") or "") in mismatch_codes for issue in issues):
        status = "mismatch"
    elif issues:
        status = "needs_reconciliation"
    elif harness_hints:
        status = "reconciled"
    elif declared_targets:
        status = "model_only"
    else:
        status = "not_applicable"
    return {
        "schema_version": "dataflow.processing.write_scope_reconciliation.v1",
        "status": status,
        "policy": (
            "union_is_a_mutation_boundary_not_a_business_answer; intersection_is_a_consensus_"
            "locator_not_a_mandatory_write; every harness-only hint must be reviewed"
        ),
        "allowed_write_envelope": [
            *[_public_range_record(item) for item in declared_targets],
            *[_public_range_record(item) for item in harness_hints],
        ],
        "consensus_ranges": consensus,
        "model_only_targets": model_only,
        "review_risks": review_risks[:40],
        "review_policy": (
            "one same-model review for harness-only observed writes and nonblank replacements "
            "supported only by the model; the model may revise either its declaration or artifact"
        ),
        "harness_hint_reviews": hint_reviews,
        "hint_decisions": [
            _public_range_record(item) for item in hint_decisions
        ],
        "boundary_scan_complete": boundary_scan_complete,
        "issues": issues[:80],
        "authority": (
            "scope_provenance_and_observed_diff_only; does_not_judge_which_business_cells_"
            "should_change"
        ),
    }


def _observe_declared_effect(
    observation: dict[str, Any],
    *,
    declared_targets: list[dict[str, Any]],
    harness_hints: list[dict[str, Any]],
    declaration_complete: bool,
    grounding_issues: list[str],
) -> dict[str, Any]:
    """Return factual contradictions between declared edit shape and workbook diff."""

    public_targets = [
        {
            key: value
            for key, value in target.items()
            if key not in {"min_col", "min_row", "max_col", "max_row"}
        }
        for target in declared_targets
    ]
    if not declared_targets:
        return {
            "schema_version": "dataflow.processing.declared_effect_observation.v1",
            "status": "not_declared",
            "declaration_complete": False,
            "targets": [],
            "grounding_issues": list(grounding_issues),
            "mismatches": [],
            "authority": "not_applicable",
        }

    workbook_diffs = [
        artifact.get("workbook_diff") or {}
        for artifact in observation.get("artifacts") or []
        if isinstance(artifact, dict) and artifact.get("kind") == "workbook"
    ]
    applicable_diffs = [diff for diff in workbook_diffs if diff.get("applicable")]
    mismatches: list[dict[str, Any]] = []
    evaluated_samples = 0
    observed_change_count = 0
    observations_truncated = len(applicable_diffs) != len(workbook_diffs)

    for diff in workbook_diffs:
        observed_change_count += int(diff.get("changed_cell_count") or 0)
        observations_truncated = bool(
            observations_truncated
            or diff.get("scan_truncated")
            or diff.get("changed_cell_samples_truncated")
        )
    for diff in applicable_diffs:
        for change in diff.get("changed_cells") or []:
            if not isinstance(change, dict):
                continue
            evaluated_samples += 1
            cell = str(change.get("cell") or "")
            matching_targets = [
                target
                for target in declared_targets
                if _declared_target_contains_cell(target, cell)
            ]
            if not matching_targets:
                matching_hints = [
                    hint
                    for hint in harness_hints
                    if _declared_target_contains_cell(hint, cell)
                ]
                if matching_hints:
                    continue
                if declaration_complete or harness_hints:
                    mismatches.append(
                        _declared_effect_mismatch_fact(
                            (
                                "change_outside_combined_write_envelope"
                                if harness_hints
                                else "change_outside_declared_write_targets"
                            ),
                            change,
                            expected_modes=[],
                        )
                    )
                continue
            compatible = any(
                _change_matches_declared_mode(
                    change,
                    str(target.get("change_mode") or ""),
                )
                for target in matching_targets
            )
            if compatible:
                continue
            modes = sorted(
                {str(target.get("change_mode") or "") for target in matching_targets},
                key=str.casefold,
            )
            code = (
                "fill_blank_overwrote_nonblank_value"
                if modes == ["fill_blank"]
                else "format_target_changed_value"
                if modes == ["format"]
                else "observed_change_contradicts_declared_mode"
            )
            mismatches.append(
                _declared_effect_mismatch_fact(code, change, expected_modes=modes)
            )

    if mismatches:
        status = "mismatch"
    elif not applicable_diffs:
        status = "unverifiable"
    elif observations_truncated or not declaration_complete:
        status = "partial_match"
    else:
        status = "match"
    return {
        "schema_version": "dataflow.processing.declared_effect_observation.v1",
        "status": status,
        "declaration_complete": declaration_complete,
        "targets": public_targets,
        "grounding_issues": list(grounding_issues),
        "observed_change_count": observed_change_count,
        "evaluated_change_sample_count": evaluated_samples,
        "observations_truncated": observations_truncated,
        "mismatches": mismatches[:40],
        "mismatches_truncated": len(mismatches) > 40,
        "authority": (
            "model_declared_expectation_compared_with_observed_input_output_diff; "
            "does_not_judge_business_correctness"
        ),
    }


def _declared_target_contains_cell(target: dict[str, Any], cell: str) -> bool:
    if "!" not in cell:
        return False
    sheet_name, coordinate = cell.rsplit("!", 1)
    if sheet_name.casefold() != str(target.get("sheet") or "").casefold():
        return False
    try:
        column, row, _, _ = range_boundaries(coordinate.replace("$", "").upper())
    except ValueError:
        return False
    return bool(
        int(target.get("min_col") or 0) <= column <= int(target.get("max_col") or 0)
        and int(target.get("min_row") or 0) <= row <= int(target.get("max_row") or 0)
    )


def _declared_write_confirmation_evidence(
    observation: dict[str, Any],
    declared_targets: list[dict[str, Any]],
) -> str:
    """Reuse exact typed-write reasons instead of demanding duplicate prose.

    The tool schema permits a confirmation without ``revision_reason``.  Such a
    call is still evidence-grounded when every observed preservation/scope risk
    is covered by a model-declared exact range carrying a substantive reason.
    Formula-frontier confirmation remains explicit because an unchanged blank
    has no observed write to bind to a write-target reason.
    """

    if observation.get("unresolved_formula_frontiers"):
        return ""
    risk_cells = sorted(
        {
            str(item.get("cell") or "")
            for item in [
                *_preservation_risks(observation),
                *_scope_review_risks(observation),
            ]
            if str(item.get("cell") or "")
        },
        key=str.casefold,
    )
    if not risk_cells:
        return ""
    evidence: list[str] = []
    for cell in risk_cells:
        matching = [
            item
            for item in declared_targets
            if _declared_target_contains_cell(item, cell)
            and len(str(item.get("reason") or "").strip()) >= 20
        ]
        if not matching:
            return ""
        target = matching[0]
        statement = (
            f"{target.get('sheet')}!{target.get('range')}: "
            f"{str(target.get('reason') or '').strip()}"
        )
        if statement not in evidence:
            evidence.append(statement)
    return " | ".join(evidence)


def _change_matches_declared_mode(change: dict[str, Any], mode: str) -> bool:
    if mode in {"replace", "structure", "create"}:
        return True
    if mode == "format":
        return not bool(change.get("value_changed"))
    if mode == "fill_blank":
        return bool(
            not change.get("value_changed")
            or change.get("before_blank") is True
        )
    return False


def _declared_effect_mismatch_fact(
    code: str,
    change: dict[str, Any],
    *,
    expected_modes: list[str],
) -> dict[str, Any]:
    return {
        "code": code,
        "cell": str(change.get("cell") or ""),
        "before": change.get("before"),
        "after": change.get("after"),
        "value_changed": bool(change.get("value_changed")),
        "style_changed": bool(change.get("style_changed")),
        "expected_modes": expected_modes,
        "authority": "observed_diff_contradicts_model_declaration",
    }


def _declared_preserve_violations(
    source: Path,
    candidate: Path,
    preserve_ranges: list[dict[str, str]],
) -> list[dict[str, Any]]:
    source_book = load_workbook(source, data_only=False, keep_links=False)
    candidate_book = load_workbook(candidate, data_only=False, keep_links=False)
    violations: list[dict[str, Any]] = []
    source_style_signatures: dict[int, tuple[Any, ...]] = {}
    candidate_style_signatures: dict[int, tuple[Any, ...]] = {}
    try:
        for item in preserve_ranges:
            sheet_name = str(item.get("sheet") or "")
            if sheet_name not in source_book.sheetnames or sheet_name not in candidate_book.sheetnames:
                continue
            try:
                min_col, min_row, max_col, max_row = range_boundaries(
                    str(item.get("range") or "")
                )
            except ValueError:
                continue
            source_sheet = source_book[sheet_name]
            candidate_sheet = candidate_book[sheet_name]
            for row in range(min_row, max_row + 1):
                for column in range(min_col, max_col + 1):
                    before = source_sheet.cell(row=row, column=column)
                    after = candidate_sheet.cell(row=row, column=column)
                    value_changed = _comparable_cell_value(
                        before.value
                    ) != _comparable_cell_value(after.value)
                    style_changed = _cell_style_signature(
                        before,
                        source_style_signatures,
                    ) != _cell_style_signature(after, candidate_style_signatures)
                    if not value_changed and not style_changed:
                        continue
                    violations.append(
                        {
                            "code": "model_declared_preserve_range_changed",
                            "cell": f"{sheet_name}!{after.coordinate}",
                            "declared_range": str(item.get("range") or ""),
                            "source_text": str(item.get("source_text") or ""),
                            "before": _bounded_cell_value(before.value),
                            "after": _bounded_cell_value(after.value),
                            "value_changed": value_changed,
                            "style_changed": style_changed,
                            "proof": "candidate contradicts its own exact model-declared preserve range",
                        }
                    )
                    if len(violations) >= 200:
                        return violations
    finally:
        source_book.close()
        candidate_book.close()
    return violations


def _assess_revision_scope(
    parent: dict[str, Any],
    *,
    current_probe_dir: Path,
    current_artifacts: list[dict[str, Any]],
    allowed_cells: list[str],
) -> dict[str, Any]:
    """Prove that a cell-local repair changed no cells outside its blocker set."""

    report: dict[str, Any] = {
        "schema_version": "dataflow.processing.candidate_revision_scope.v1",
        "applies": True,
        "allowed_cells": list(allowed_cells),
        "valid": False,
        "artifact_diffs": [],
        "outside_allowed_cells": [],
        "policy": (
            "cell-local factual repairs may change only the cells whose failure was "
            "proved; operand references are evidence, not write authority"
        ),
    }
    parent_probe_dir = Path(str(parent.get("probe_dir") or ""))
    if not parent_probe_dir.is_dir():
        report["reason"] = "parent_probe_directory_missing"
        return report
    allowed = {str(cell).casefold() for cell in allowed_cells}
    outside: set[str] = set()
    comparable = 0
    for artifact in current_artifacts:
        if not isinstance(artifact, dict) or artifact.get("kind") != "workbook":
            continue
        name = str(artifact.get("name") or "")
        parent_path = parent_probe_dir / "o" / name
        current_path = current_probe_dir / "o" / name
        if not parent_path.is_file() or not current_path.is_file():
            continue
        comparable += 1
        diff = _bounded_workbook_diff(
            parent_path,
            current_path,
            max_changed_samples=120,
        )
        changed = [
            str(item.get("cell") or "")
            for item in diff.get("changed_cells") or []
            if isinstance(item, dict) and str(item.get("cell") or "")
        ]
        complete = bool(
            diff.get("applicable")
            and not diff.get("scan_truncated")
            and int(diff.get("changed_cell_count") or 0) == len(changed)
        )
        if not complete:
            report["reason"] = "revision_diff_not_complete"
        outside.update(cell for cell in changed if cell.casefold() not in allowed)
        report["artifact_diffs"].append(
            {
                "name": name,
                "complete": complete,
                "changed_cell_count": diff.get("changed_cell_count"),
                "changed_cells": changed,
            }
        )
    report["outside_allowed_cells"] = sorted(outside, key=str.casefold)
    report["valid"] = bool(
        comparable
        and not outside
        and all(item.get("complete") for item in report["artifact_diffs"])
    )
    if not comparable:
        report["reason"] = "no_comparable_workbook_artifact"
    elif outside:
        report["reason"] = "revision_changed_cells_outside_proven_failure_scope"
    elif report["valid"]:
        report["reason"] = "revision_confined_to_proven_failure_cells"
    return report


def _observe_artifact(path: Path, *, output_dir: Path) -> dict[str, Any]:
    resolved = path.resolve()
    root = output_dir.resolve()
    if root not in resolved.parents:
        return {
            "name": path.name,
            "readable": False,
            "error": "artifact_outside_probe_output",
        }
    report: dict[str, Any] = {
        "name": path.name,
        "suffix": path.suffix.casefold(),
        "size_bytes": path.stat().st_size if path.exists() else 0,
        "readable": False,
    }
    try:
        if report["size_bytes"] <= 0:
            raise ValueError("empty artifact")
        suffix = path.suffix.casefold()
        if suffix == ".csv":
            sample = pd.read_csv(path, nrows=12)
            report.update(
                {
                    "kind": "csv",
                    "columns": [str(column) for column in sample.columns[:40]],
                    "sample_row_count": int(len(sample)),
                    "sample": sample.head(5).where(pd.notna(sample), None).to_dict(orient="records"),
                }
            )
        elif suffix in {".xlsx", ".xlsm", ".xltx", ".xltm"}:
            workbook = load_workbook(path, read_only=True, data_only=False, keep_links=False)
            try:
                sheets: list[dict[str, Any]] = []
                formula_error_cells: list[str] = []
                for worksheet in workbook.worksheets[:24]:
                    sheets.append(
                        {
                            "sheet": worksheet.title,
                            "dimension": worksheet.calculate_dimension(),
                            "max_row": int(worksheet.max_row or 0),
                            "max_column": int(worksheet.max_column or 0),
                        }
                    )
                    scanned = 0
                    for row in worksheet.iter_rows():
                        for cell in row:
                            scanned += 1
                            value = cell.value
                            if isinstance(value, str) and any(
                                marker in value.upper()
                                for marker in ("#REF!", "#VALUE!", "#NAME?", "#DIV/0!")
                            ):
                                formula_error_cells.append(f"{worksheet.title}!{cell.coordinate}")
                            if scanned >= 5000 or len(formula_error_cells) >= 40:
                                break
                        if scanned >= 5000 or len(formula_error_cells) >= 40:
                            break
                report.update(
                    {
                        "kind": "workbook",
                        "sheets": sheets,
                        "formula_error_cells": formula_error_cells,
                        "formula_error_scan_truncated": any(
                            sheet["max_row"] * sheet["max_column"] > 5000 for sheet in sheets
                        ),
                    }
                )
            finally:
                workbook.close()
        else:
            report["kind"] = "file"
        report["readable"] = True
    except Exception as exc:
        report["error"] = f"{type(exc).__name__}: {exc}"
    return report


def _attach_workbook_diffs(
    observations: list[dict[str, Any]],
    *,
    output_files: list[Path],
    workspace_root: Path,
    write_scope_ranges: list[dict[str, Any]] | None = None,
) -> None:
    source_workbooks = sorted(
        path
        for path in workspace_root.iterdir()
        if path.is_file() and path.suffix.casefold() in {".xlsx", ".xlsm", ".xltx", ".xltm"}
    )
    for observation, output_file in zip(observations, output_files):
        if observation.get("kind") != "workbook" or not observation.get("readable"):
            continue
        source = _select_source_workbook(source_workbooks, output_file)
        if source is None:
            observation["workbook_diff"] = {
                "applicable": False,
                "reason": "source_workbook_ambiguous_or_missing",
                "source_count": len(source_workbooks),
            }
            observation["formula_error_comparison"] = {
                "applicable": False,
                "reason": "source_workbook_ambiguous_or_missing",
            }
            observation["preexisting_formula_error_cells"] = []
            observation["new_formula_error_cells"] = list(
                observation.get("formula_error_cells") or []
            )
            continue
        observation["workbook_diff"] = _bounded_workbook_diff(
            source,
            output_file,
            write_scope_ranges=write_scope_ranges,
        )
        _attach_formula_error_comparison(
            observation,
            source=source,
            candidate=output_file,
        )


def _attach_formula_error_comparison(
    observation: dict[str, Any],
    *,
    source: Path,
    candidate: Path,
) -> None:
    """Classify bounded output formula errors against the executed input."""

    observed = [str(cell) for cell in observation.get("formula_error_cells") or []]
    if not observed:
        observation["formula_error_comparison"] = {
            "applicable": True,
            "source": source.name,
            "observed_error_count": 0,
        }
        observation["preexisting_formula_error_cells"] = []
        observation["new_formula_error_cells"] = []
        return

    preexisting: list[str] = []
    introduced: list[str] = []
    source_workbook = None
    candidate_workbook = None
    try:
        source_workbook = load_workbook(
            source,
            read_only=True,
            data_only=False,
            keep_links=False,
        )
        candidate_workbook = load_workbook(
            candidate,
            read_only=True,
            data_only=False,
            keep_links=False,
        )
        for cell_id in observed:
            if "!" not in cell_id:
                introduced.append(cell_id)
                continue
            sheet_name, coordinate = cell_id.rsplit("!", 1)
            if (
                sheet_name not in source_workbook.sheetnames
                or sheet_name not in candidate_workbook.sheetnames
            ):
                introduced.append(cell_id)
                continue
            source_value = source_workbook[sheet_name][coordinate].value
            candidate_value = candidate_workbook[sheet_name][coordinate].value
            markers = ("#REF!", "#VALUE!", "#NAME?", "#DIV/0!")
            source_markers = {
                marker
                for marker in markers
                if isinstance(source_value, str) and marker in source_value.upper()
            }
            candidate_markers = {
                marker
                for marker in markers
                if isinstance(candidate_value, str) and marker in candidate_value.upper()
            }
            if candidate_markers and candidate_markers == source_markers:
                preexisting.append(cell_id)
            else:
                introduced.append(cell_id)
    except Exception as exc:
        observation["formula_error_comparison"] = {
            "applicable": False,
            "reason": (
                "source_formula_error_comparison_failed:"
                f"{type(exc).__name__}:{_bounded_text(exc, 240)}"
            ),
            "source": source.name,
        }
        observation["preexisting_formula_error_cells"] = []
        observation["new_formula_error_cells"] = observed
        return
    finally:
        if source_workbook is not None:
            source_workbook.close()
        if candidate_workbook is not None:
            candidate_workbook.close()

    observation["formula_error_comparison"] = {
        "applicable": True,
        "source": source.name,
        "observed_error_count": len(observed),
        "preexisting_error_count": len(preexisting),
        "new_error_count": len(introduced),
    }
    observation["preexisting_formula_error_cells"] = preexisting
    observation["new_formula_error_cells"] = introduced


def _select_source_workbook(sources: list[Path], output: Path) -> Path | None:
    exact = [source for source in sources if source.name.casefold() == output.name.casefold()]
    if len(exact) == 1:
        return exact[0]
    return sources[0] if len(sources) == 1 else None


def _resolve_simple_reference(
    workbook: Any,
    *,
    default_sheet: str,
    reference: str,
) -> tuple[str, Any] | None:
    match = _SIMPLE_CELL_REFERENCE_RE.fullmatch(str(reference or "").strip())
    if match is None:
        return None
    raw_sheet = match.group("quoted") or match.group("plain") or default_sheet
    sheet_name = str(raw_sheet).replace("''", "'")
    lookup = {str(name).casefold(): str(name) for name in workbook.sheetnames}
    resolved_sheet = lookup.get(sheet_name.casefold())
    if resolved_sheet is None:
        return None
    coordinate = f"{match.group('column').upper()}{match.group('row')}"
    return resolved_sheet, workbook[resolved_sheet][coordinate]


def _is_nonnumeric_text(value: Any) -> bool:
    if not isinstance(value, str) or value.startswith("="):
        return False
    text = value.strip()
    if not text:
        return False
    if text.upper().startswith(("#REF!", "#VALUE!", "#NAME?", "#DIV/0!")):
        return True
    try:
        float(text.replace(",", ""))
    except ValueError:
        return True
    return False


def _proven_formula_type_issues(
    workbook: Any,
    worksheet: Any,
    cell: Any,
) -> list[dict[str, Any]]:
    """Prove a narrow Excel type error without guessing formula semantics.

    The check intentionally covers only a direct binary arithmetic expression
    such as ``=C24-B24``.  If either operand is an observed nonnumeric text
    cell, Excel cannot perform the requested arithmetic.  Functions,
    conditionals, named ranges, arrays, and complex expressions remain
    unknown and never become blockers here.
    """

    formula = _formula_text(cell.value)
    if formula is None:
        return []
    try:
        items = [item for item in Tokenizer(formula).items if item.type != "WSPACE"]
    except Exception:
        return []
    if len(items) != 3:
        return []
    left, operator, right = items
    if (
        left.type != "OPERAND"
        or left.subtype != "RANGE"
        or operator.type != "OPERATOR-INFIX"
        or operator.value not in {"+", "-", "*", "/", "^"}
        or right.type != "OPERAND"
        or right.subtype != "RANGE"
    ):
        return []
    issues: list[dict[str, Any]] = []
    for token in (left, right):
        resolved = _resolve_simple_reference(
            workbook,
            default_sheet=worksheet.title,
            reference=token.value,
        )
        if resolved is None:
            continue
        source_sheet, source_cell = resolved
        if not _is_nonnumeric_text(source_cell.value):
            continue
        issues.append(
            {
                "code": "direct_arithmetic_references_nonnumeric_text",
                "cell": f"{worksheet.title}!{cell.coordinate}",
                "formula": _bounded_text(formula, 240),
                "operand_reference": f"{source_sheet}!{source_cell.coordinate}",
                "observed_operand": _bounded_text(source_cell.value, 120),
                "proof": (
                    "direct binary Excel arithmetic over an observed nonnumeric text cell"
                ),
            }
        )
    return issues


def _formula_pattern_warning(worksheet: Any, cell: Any) -> dict[str, Any] | None:
    column = int(cell.column)
    if column <= 1:
        return None
    left = worksheet.cell(row=int(cell.row), column=column - 1)
    right = worksheet.cell(row=int(cell.row), column=column + 1)
    left_formula = _formula_text(left.value)
    right_formula = _formula_text(right.value)
    if left_formula is None or right_formula is None:
        return None
    if not int(cell.style_id or 0) or not (
        int(left.style_id or 0) == int(cell.style_id or 0) == int(right.style_id or 0)
    ):
        return None
    try:
        from_left = Translator(
            left_formula,
            origin=left.coordinate,
        ).translate_formula(cell.coordinate)
        from_right = Translator(
            right_formula,
            origin=right.coordinate,
        ).translate_formula(cell.coordinate)
    except Exception:
        return None
    if str(from_left).casefold() != str(from_right).casefold():
        return None
    current = _formula_text(cell.value)
    if current is not None and current.casefold() == str(from_left).casefold():
        return None
    return {
        "code": "two_sided_formula_translation_disagrees_with_candidate",
        "cell": f"{worksheet.title}!{cell.coordinate}",
        "observed": _bounded_cell_value(cell.value),
        "translated_formula": _bounded_text(from_left, 240),
        "source_cells": [
            f"{worksheet.title}!{left.coordinate}",
            f"{worksheet.title}!{right.coordinate}",
        ],
        "authority": "advisory",
    }


def _bounded_workbook_diff(
    source: Path,
    candidate: Path,
    *,
    max_changed_samples: int = 60,
    max_loaded_cells: int = 250_000,
    write_scope_ranges: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Return neutral input/output facts without interpreting task semantics."""

    report: dict[str, Any] = {
        "schema_version": "dataflow.processing.candidate_workbook_diff.v1",
        "applicable": True,
        "source": source.name,
        "candidate": candidate.name,
        "scan_truncated": False,
        "changed_cell_count": 0,
        "value_change_count": 0,
        "style_only_change_count": 0,
        "formula_change_count": 0,
        "style_change_count": 0,
        "changed_cells": [],
        "changed_sheet_summary": [],
        "proven_formula_issues": [],
        "formula_pattern_warnings": [],
        "preservation_risks": [],
        "changed_cells_policy": (
            "bounded samples of observed input/output differences; sample truncation does not mean "
            "the candidate execution or workbook is incomplete"
        ),
    }
    scope_ranges = [
        item for item in (write_scope_ranges or []) if isinstance(item, dict)
    ]
    range_hit_counts = [
        {
            "sheet": str(item.get("sheet") or ""),
            "range": str(item.get("range") or ""),
            "changed_cell_count": 0,
        }
        for item in scope_ranges
    ]
    report["write_scope_scan"] = {
        "applicable": bool(scope_ranges),
        "scan_complete": False,
        "scope_ranges": [
            {
                "sheet": str(item.get("sheet") or ""),
                "range": str(item.get("range") or ""),
            }
            for item in scope_ranges
        ],
        "range_hit_counts": range_hit_counts,
        "outside_scope_change_count": 0,
        "outside_scope_changes": [],
        "policy": "full scanned cell diff against model/profile union; ranges are not mandatory writes",
    }
    if source.stat().st_size + candidate.stat().st_size > 80_000_000:
        report.update(
            {
                "scan_truncated": True,
                "reason": "combined_workbook_size_exceeds_probe_diff_budget",
            }
        )
        return report
    source_book = load_workbook(
        source,
        data_only=False,
        keep_links=False,
        keep_vba=source.suffix.casefold() in {".xlsm", ".xltm"},
    )
    candidate_book = load_workbook(
        candidate,
        data_only=False,
        keep_links=False,
        keep_vba=candidate.suffix.casefold() in {".xlsm", ".xltm"},
    )
    try:
        source_names = list(source_book.sheetnames)
        candidate_names = list(candidate_book.sheetnames)
        report.update(
            {
                "source_sheet_order": source_names,
                "candidate_sheet_order": candidate_names,
                "added_sheets": [name for name in candidate_names if name not in source_names],
                "missing_sheets": [name for name in source_names if name not in candidate_names],
                "sheet_order_changed": source_names != candidate_names,
            }
        )
        loaded_cells = 0
        object_changes: list[dict[str, Any]] = []
        changed_by_sheet: dict[str, dict[str, int]] = {}
        source_style_signatures: dict[int, tuple[Any, ...]] = {}
        candidate_style_signatures: dict[int, tuple[Any, ...]] = {}
        for sheet_name in source_names:
            if sheet_name not in candidate_book.sheetnames:
                continue
            source_sheet = source_book[sheet_name]
            candidate_sheet = candidate_book[sheet_name]
            coordinates = set(source_sheet._cells) | set(candidate_sheet._cells)
            loaded_cells += len(coordinates)
            if loaded_cells > max_loaded_cells:
                report["scan_truncated"] = True
                report["reason"] = "materialized_cell_count_exceeds_probe_diff_budget"
                break
            for row, column in sorted(coordinates):
                before = source_sheet.cell(row=row, column=column)
                after = candidate_sheet.cell(row=row, column=column)
                value_changed = _comparable_cell_value(before.value) != _comparable_cell_value(
                    after.value
                )
                style_changed = _cell_style_signature(
                    before,
                    source_style_signatures,
                ) != _cell_style_signature(
                    after,
                    candidate_style_signatures,
                )
                if not value_changed and not style_changed:
                    continue
                if scope_ranges:
                    cell_name = f"{sheet_name}!{after.coordinate}"
                    matching_scope_indexes = [
                        index
                        for index, scope in enumerate(scope_ranges)
                        if _declared_target_contains_cell(scope, cell_name)
                    ]
                    if matching_scope_indexes:
                        for index in matching_scope_indexes:
                            range_hit_counts[index]["changed_cell_count"] += 1
                    else:
                        scope_scan = report["write_scope_scan"]
                        scope_scan["outside_scope_change_count"] += 1
                        if len(scope_scan["outside_scope_changes"]) < 40:
                            scope_scan["outside_scope_changes"].append(
                                {
                                    "cell": cell_name,
                                    "before": _bounded_cell_value(before.value),
                                    "after": _bounded_cell_value(after.value),
                                    "value_changed": value_changed,
                                    "style_changed": style_changed,
                                }
                            )
                report["changed_cell_count"] += 1
                sheet_changes = changed_by_sheet.setdefault(
                    sheet_name,
                    {
                        "changed_cells": 0,
                        "value_changes": 0,
                        "style_changes": 0,
                        "style_only_changes": 0,
                        "formula_changes": 0,
                    },
                )
                sheet_changes["changed_cells"] += 1
                if value_changed:
                    report["value_change_count"] += 1
                    sheet_changes["value_changes"] += 1
                if style_changed:
                    report["style_change_count"] += 1
                    sheet_changes["style_changes"] += 1
                    if not value_changed:
                        report["style_only_change_count"] += 1
                        sheet_changes["style_only_changes"] += 1
                before_formula = _formula_text(before.value).startswith("=")
                after_formula = _formula_text(after.value).startswith("=")
                if value_changed and (before_formula or after_formula):
                    report["formula_change_count"] += 1
                    sheet_changes["formula_changes"] += 1
                if value_changed and after_formula and len(report["proven_formula_issues"]) < 40:
                    report["proven_formula_issues"].extend(
                        _proven_formula_type_issues(
                            candidate_book,
                            candidate_sheet,
                            after,
                        )[: 40 - len(report["proven_formula_issues"])]
                    )
                if value_changed and len(report["formula_pattern_warnings"]) < 40:
                    warning = _formula_pattern_warning(candidate_sheet, after)
                    if warning is not None:
                        report["formula_pattern_warnings"].append(warning)
                if value_changed and len(report["preservation_risks"]) < 40:
                    risk = _destructive_value_transition(
                        sheet_name=sheet_name,
                        before=before,
                        after=after,
                    )
                    if risk is not None:
                        report["preservation_risks"].append(risk)
                if len(report["changed_cells"]) < max_changed_samples:
                    report["changed_cells"].append(
                        {
                            "cell": f"{sheet_name}!{after.coordinate}",
                            "before": _bounded_cell_value(before.value),
                            "after": _bounded_cell_value(after.value),
                            "before_blank": _cell_value_is_blank(before.value),
                            "after_blank": _cell_value_is_blank(after.value),
                            "value_changed": value_changed,
                            "style_changed": style_changed,
                        }
                    )
            source_objects = {
                "charts": len(source_sheet._charts),
                "images": len(source_sheet._images),
                "tables": len(source_sheet.tables),
                "merged_ranges": len(source_sheet.merged_cells.ranges),
            }
            candidate_objects = {
                "charts": len(candidate_sheet._charts),
                "images": len(candidate_sheet._images),
                "tables": len(candidate_sheet.tables),
                "merged_ranges": len(candidate_sheet.merged_cells.ranges),
            }
            if source_objects != candidate_objects:
                object_changes.append(
                    {
                        "sheet": sheet_name,
                        "before": source_objects,
                        "after": candidate_objects,
                    }
                )
        report["object_changes"] = object_changes[:24]
        report["changed_sheet_summary"] = [
            {"sheet": sheet_name, **counts}
            for sheet_name, counts in sorted(changed_by_sheet.items())
        ][:24]
        report["changed_cell_samples_truncated"] = bool(
            report["changed_cell_count"] > len(report["changed_cells"])
        )
        report["preservation_risk_count"] = len(report["preservation_risks"])
        report["preservation_risks_truncated"] = bool(
            len(report["preservation_risks"]) >= 40
        )
        report["write_scope_scan"]["scan_complete"] = not report["scan_truncated"]
    except Exception as exc:
        report.update(
            {
                "applicable": False,
                "reason": f"workbook_diff_failed:{type(exc).__name__}:{_bounded_text(exc, 240)}",
            }
        )
    finally:
        source_book.close()
        candidate_book.close()
    return report


def _destructive_value_transition(
    *,
    sheet_name: str,
    before: Any,
    after: Any,
) -> dict[str, Any] | None:
    """Classify observable high-impact edits without guessing task semantics."""

    before_value = before.value
    after_value = after.value
    before_formula = _formula_text(before_value).startswith("=")
    after_formula = _formula_text(after_value).startswith("=")
    code = ""
    if before_formula and not after_formula:
        code = "existing_formula_replaced_by_nonformula"
    elif before_value is not None and after_value is None:
        code = "existing_nonempty_cell_cleared"
    elif (
        isinstance(before_value, str)
        and before_value.strip()
        and not before_formula
        and (after_formula or not isinstance(after_value, str))
    ):
        code = "existing_text_replaced_by_nontext"
    if not code:
        return None
    return {
        "code": code,
        "cell": f"{sheet_name}!{after.coordinate}",
        "before": _bounded_cell_value(before_value),
        "after": _bounded_cell_value(after_value),
        "authority": "requires_same_model_confirmation_or_revision",
    }


def _formula_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    text = getattr(value, "text", None)
    return str(text or "")


def _comparable_cell_value(value: Any) -> Any:
    text = getattr(value, "text", None)
    reference = getattr(value, "ref", None)
    if text is not None or reference is not None:
        return (type(value).__name__, str(text or ""), str(reference or ""))
    return value


def _cell_value_is_blank(value: Any) -> bool:
    return bool(value is None or (isinstance(value, str) and not value.strip()))


def _bounded_cell_value(value: Any) -> str:
    comparable = _comparable_cell_value(value)
    if isinstance(comparable, tuple):
        kind, text, reference = comparable
        return _bounded_text(f"{kind}(ref={reference}, text={text})")
    return _bounded_text(value)


def _cell_style_signature(
    cell: Any,
    cache: dict[int, tuple[Any, ...]],
) -> tuple[Any, ...]:
    """Return a cross-workbook style signature, cached per local style id."""

    style_id = int(cell.style_id)
    signature = cache.get(style_id)
    if signature is None:
        signature = (
            copy(cell.font),
            copy(cell.fill),
            copy(cell.border),
            copy(cell.alignment),
            copy(cell.protection),
            cell.number_format,
        )
        cache[style_id] = signature
    return signature
